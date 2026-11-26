import os
import time
import json
import numpy as np
from ast import literal_eval
from django.db import connection
from sklearn.cluster import AgglomerativeClustering
from dotenv import load_dotenv
from google import genai
from google.genai import types
from .models import Disciplina

load_dotenv()
client = genai.Client(api_key=os.getenv("GEMINI_KEY"))


def gerar_embedding_texto(texto: str) -> list[float] | None:
    """
    Gera o vetor de 768 posições para o texto/tópicos informados.
    """
    while True:
        try:
            texto_para_embedding = f"Disciplina universitária, conteúdo acadêmico e ementa sobre: {texto}"
            resultado = client.models.embed_content(
                model="gemini-embedding-2",
                contents=texto_para_embedding,
                config=types.EmbedContentConfig(
                    task_type="SEMANTIC_SIMILARITY",
                    output_dimensionality=768
                )
            )
            return resultado.embeddings[0].values
        except Exception as e:
            if "429" in str(e) or "quota" in str(e).lower() or "rate" in str(e).lower():
                print("Rate limit atingido, aguardando 60s...")
                time.sleep(60)
            else:
                print(f"Erro ao gerar embedding: {e}")
                return None


def _calcular_vetor_historico(codigos: list[str]) -> np.ndarray | None:
    """
    Busca os embeddings das disciplinas cursadas e calcula o vetor médio.
    """
    if not codigos:
        return None

    embeddings_raw = (
        Disciplina.objects.filter(codigo__in=codigos, embedding__isnull=False)
        .values_list("embedding", flat=True)
    )

    vetores = [
        literal_eval(emb) if isinstance(emb, str) else emb
        for emb in embeddings_raw
        if emb is not None
    ]

    if not vetores:
        return None

    return np.mean(np.array(vetores, dtype=np.float32), axis=0)


def _buscar_candidatas(query_vec, grade, p_excluir, limite, filtrar_horario):
    vetor_txt = str(query_vec.tolist())

    with connection.cursor() as cursor:
        if filtrar_horario:
            cursor.execute(
                """
                SELECT * FROM match_disciplinas_horario_livre(
                    query_embedding => %s::public.vector,
                    p_grade => %s::jsonb,
                    p_excluir => %s::text[],
                    match_count => %s::integer
                );
                """,
                [vetor_txt, json.dumps(grade), p_excluir, limite],
            )
        else:
            # sem filtro: ignora horários e só não repete o que já está na grade
            excluir = p_excluir + [g["codigo"] for g in grade]
            cursor.execute(
                f"""
                SELECT codigo, nome, carga_horaria,
                       1 - (embedding <=> %s::public.vector) AS similarity
                FROM {Disciplina._meta.db_table}
                WHERE embedding IS NOT NULL
                  AND codigo <> ALL(%s::text[])
                ORDER BY embedding <=> %s::public.vector
                LIMIT %s;
                """,
                [vetor_txt, excluir, vetor_txt, limite],
            )

        colunas = [col[0] for col in cursor.description]
        return [dict(zip(colunas, row)) for row in cursor.fetchall()]
    
def gerar_recomendacoes_agrupadas(
    codigos: list[str] = None,
    topicos: list[str] = None,
    grade: list[dict] = None,
    excluir: list[str] = None,
    filtrar_horario=False,
    limite_busca: int = 30,
    max_por_cluster: int = 3,
    peso_interesse: float = 0.7
):
    codigos = codigos or []
    topicos = topicos or []
    grade = grade or []
    # Exclui tanto as DCGs usadas como referência quanto outras já cursadas (ex: obrigatórias)
    p_excluir = list(set(codigos + (excluir or [])))

    if not codigos and not topicos:
        return []

    # 1. Monta o vetor de histórico e/ou o vetor de tópicos de interesse
    vetor_historico = _calcular_vetor_historico(codigos)
    vetor_interesse = None

    if topicos:
        texto_interesse = topicos if isinstance(topicos, str) else ", ".join(topicos)
        emb_topicos = gerar_embedding_texto(texto_interesse)
        if emb_topicos is not None:
            vetor_interesse = np.array(emb_topicos, dtype=np.float32)

    # 2. Combina os vetores conforme o que o usuário preencheu
    if vetor_interesse is not None and vetor_historico is not None:
        query_vec = (vetor_interesse * peso_interesse) + (vetor_historico * (1.0 - peso_interesse))
    elif vetor_interesse is not None:
        query_vec = vetor_interesse
    elif vetor_historico is not None:
        query_vec = vetor_historico
    else:
        return []

    # Normaliza o vetor resultante para manter consistência na distância de cosseno
    norma = np.linalg.norm(query_vec)
    if norma > 0:
        query_vec = query_vec / norma

    # 3. Chama a nova função SQL passando vetor, grade (JSONB), exclusões e limite
    recomendacoes = _buscar_candidatas(query_vec, grade, p_excluir, limite_busca, filtrar_horario)

    if not recomendacoes:
        return []

    # Mapeia metadados retornados pelo SQL (turmas_livres, carga_horaria, similarity)
    rec_por_codigo = {r["codigo"]: r for r in recomendacoes}
    top_codigos = [r["codigo"] for r in recomendacoes]

    dados = list(
        Disciplina.objects.filter(codigo__in=top_codigos, embedding__isnull=False)
        .values("codigo", "nome", "embedding")
    )

    if not dados:
        return []

    # Restaura a ordem exata de similaridade devolvida pelo PostgreSQL
    ordem_ranking = {cod: idx for idx, cod in enumerate(top_codigos)}
    dados.sort(key=lambda d: ordem_ranking[d["codigo"]])

    def formatar_item(d: dict) -> dict:
        meta = rec_por_codigo[d["codigo"]]
        return {
            "codigo": d["codigo"],
            "nome": d["nome"],
            "carga_horaria": meta.get("carga_horaria"),
            "similarity": round(float(meta.get("similarity", 0)), 4),
            "turmas_livres": meta.get("turmas_livres") or [],
        }

    # Proteção contra amostra única no AgglomerativeClustering mantendo o formato esperado pelo front
    if len(dados) == 1:
        return [{
            "cluster_id": 0,
            "total_encontrados": 1,
            "disciplinas": [formatar_item(dados[0])]
        }]

    # 4. Agrupamento por similaridade entre as recomendadas
    X = np.array([
        literal_eval(d["embedding"]) if isinstance(d["embedding"], str) else d["embedding"]
        for d in dados
    ])

    clusterizador = AgglomerativeClustering(
        n_clusters=None,
        distance_threshold=0.15,
        metric="cosine",
        linkage="average"
    )
    labels = clusterizador.fit_predict(X)

    clusters_map = {}
    ordem_clusters = []

    for d, label in zip(dados, labels):
        label_int = int(label)
        if label_int not in clusters_map:
            clusters_map[label_int] = []
            ordem_clusters.append(label_int)
        clusters_map[label_int].append(formatar_item(d))

    # Ordena os grupos pela relevância da melhor disciplina de cada cluster
    resultado = []
    for idx, cluster_id in enumerate(ordem_clusters):
        resultado.append({
            "cluster_id": idx,
            "total_encontrados": len(clusters_map[cluster_id]),
            "disciplinas": clusters_map[cluster_id][:max_por_cluster]
        })

    return resultado