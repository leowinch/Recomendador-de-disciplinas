from django.shortcuts import render
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from pypdf.errors import PdfReadError
from .services import gerar_recomendacoes_agrupadas
from .historico import resumir_historico
from .catalogo import buscar_disciplinas, detalhar_disciplina
from .obrigatorias import recomendar_obrigatorias

TAMANHO_MAX_HISTORICO = 5 * 1024 * 1024  # 5 MB

class RecomendacaoView(APIView):
    """
    Recebe códigos de DCGs cursadas, tópicos de interesse, grade atual e lista
    de exclusão via POST, executa a busca semântica sem choque de horário
    e devolve os clusters formatados.
    """
    def post(self, request):
        codigos = request.data.get('codigos', [])
        topicos = request.data.get('topicos', [])
        grade = request.data.get('grade', [])
        excluir = request.data.get('excluir', [])
        filtrar_horario = request.data.get('filtrar_horario') is True

        if not isinstance(codigos, list):
            codigos = []
        if not isinstance(topicos, list):
            topicos = []
        if not isinstance(excluir, list):
            excluir = []
        if not isinstance(grade, list):
            grade = []

        # Sanitiza 'grade' para evitar erro no jsonb_to_recordset do PostgreSQL
        grade_valida = [
            {"codigo": str(item["codigo"]), "turma": str(item["turma"])}
            for item in grade
            if isinstance(item, dict) and item.get("codigo") and item.get("turma") is not None
        ]
        excluir_valido = [str(c) for c in excluir if c]

        if not codigos and not topicos:
            return Response(
                {"erro": "Envie ao menos uma disciplina cursada ou um tópico de interesse."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            resultado = gerar_recomendacoes_agrupadas(
                codigos=codigos,
                topicos=topicos,
                grade=grade_valida,
                excluir=excluir_valido,
                filtrar_horario=filtrar_horario,
            )

            return Response({
                "sucesso": True,
                "total_clusters": len(resultado),
                "clusters": resultado
            }, status=status.HTTP_200_OK)

        except Exception as e:
            return Response(
                {"erro": f"Erro interno no servidor: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

class HistoricoView(APIView):
    """
    Recebe o PDF do histórico escolar (campo 'arquivo', multipart) e devolve
    os códigos extraídos. O arquivo é lido em memória e não é salvo.
    """
    parser_classes = [MultiPartParser]

    def post(self, request):
        arquivo = request.FILES.get('arquivo')

        if not arquivo:
            return Response(
                {"erro": "Envie o PDF do histórico no campo 'arquivo'."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if arquivo.size > TAMANHO_MAX_HISTORICO:
            return Response(
                {"erro": "Arquivo maior que 5 MB."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if arquivo.read(5) != b'%PDF-':
            return Response(
                {"erro": "O arquivo enviado não é um PDF."},
                status=status.HTTP_400_BAD_REQUEST
            )
        arquivo.seek(0)

        try:
            resultado = resumir_historico(arquivo)
        except PdfReadError:
            return Response(
                {"erro": "Não foi possível ler o PDF."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not resultado['disciplinas']:
            return Response(
                {"erro": "Nenhuma disciplina encontrada. O PDF é o histórico do Portal do Aluno UFSM?"},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY
            )

        return Response({"sucesso": True, **resultado}, status=status.HTTP_200_OK)


class ObrigatoriasPendentesView(APIView):
    """
    Recebe 'curso', 'versao', 'ingresso' e 'disciplinas' como devolvidos pelo
    /api/importar-historico/ e devolve as obrigatórias atrasadas e as do
    semestre em que o aluno está, só da versão de currículo do aluno.
    """
    def post(self, request):
        curso = request.data.get('curso')
        versao = request.data.get('versao')
        ingresso = request.data.get('ingresso')
        disciplinas = request.data.get('disciplinas', [])

        if not curso or not isinstance(curso, str):
            return Response(
                {"erro": "Envie o nome do curso no campo 'curso'."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if not versao or not isinstance(versao, str):
            return Response(
                {"erro": "Envie a versão do currículo no campo 'versao'."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if (
            not isinstance(ingresso, dict)
            or type(ingresso.get('ano')) is not int
            or ingresso.get('semestre') not in (1, 2)
        ):
            return Response(
                {"erro": "Envie o período de ingresso no campo 'ingresso' ({ano, semestre})."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if not isinstance(disciplinas, list) or not all(isinstance(d, dict) for d in disciplinas):
            return Response(
                {"erro": "Envie as disciplinas do histórico no campo 'disciplinas'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        resultado = recomendar_obrigatorias(curso, versao, ingresso, disciplinas, timezone.localdate())
        if resultado is None:
            return Response(
                {"erro": f"Currículo {versao} do curso {curso} não encontrado."},
                status=status.HTTP_404_NOT_FOUND
            )
        return Response({"sucesso": True, **resultado}, status=status.HTTP_200_OK)


class BuscaDisciplinaView(APIView):
    """GET ?q=termo — busca disciplinas por código ou nome, já com as turmas e horários."""
    def get(self, request):
        q = request.query_params.get('q', '').strip()
        if len(q) < 2:
            return Response(
                {"erro": "Digite ao menos 2 caracteres."},
                status=status.HTTP_400_BAD_REQUEST
            )
        return Response({"disciplinas": buscar_disciplinas(q)}, status=status.HTTP_200_OK)


class DetalheDisciplinaView(APIView):
    """Dados de uma disciplina para o modal: turmas/horários, ementa, objetivo e cursos."""
    def get(self, request, codigo):
        disciplina = detalhar_disciplina(codigo)
        if not disciplina:
            return Response(
                {"erro": f"Disciplina {codigo} não encontrada."},
                status=status.HTTP_404_NOT_FOUND
            )
        return Response(disciplina, status=status.HTTP_200_OK)
