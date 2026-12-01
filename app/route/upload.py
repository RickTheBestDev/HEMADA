# Arquivo: app/route/upload.py
"""
Módulo de Upload e Inteligência Documental do HEMADA.
Responsável por receber arquivos PDF, validar formato e integridade,
extrair texto via PyMuPDF e processar a análise inteligente estruturada via Groq API.
Suporta documentos pequenos e extensos com divisão em partes, controle rigoroso
de taxa de tokens (TPM), retry automático com espera progressiva e consolidação em Python.
"""

import os
import re
import json
import time
import logging
import requests
import pymupdf
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Depends

from app.database import SessionLocal, Usuario
from app.model.documento import Documento
from app.auth import obter_usuario_atual

logger = logging.getLogger("hemada.upload")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

upload = APIRouter()

# Limite máximo de tamanho do arquivo para upload: 10 Megabytes (em bytes)
TAMANHO_MAXIMO_BYTES = 10 * 1024 * 1024

# Limite de caracteres por parte para envio à Groq (~1.500 tokens de entrada)
# Reduzido para 6.000 caracteres para operar com folga dentro do teto de 8.000 TPM da Groq
LIMITE_CARACTERES_PARTE = 6000

# Tamanho mínimo de bloco para tentar subdivisão em caso de falha de JSON da IA
LIMITE_MINIMO_SUBDIVISAO = 1200

# Limite explícito de tokens de saída para evitar respostas cortadas no meio do JSON
MAX_COMPLETION_TOKENS_GROQ = 2048

# Pausa preventiva entre partes de documentos extensos (em segundos)
# Permite a recarga contínua da cota de tokens (~133 tokens/segundo)
PAUSA_ENTRE_PARTES_SEGUNDOS = 3.0

# Número máximo de tentativas de retry para erros temporários (como HTTP 429)
MAXIMO_TENTATIVAS_RETRY = 3

# Tempo padrão de espera quando a Groq não especificar no cabeçalho ou mensagem
TEMPO_ESPERA_PADRAO_RETRY = 3.0

# Modelo padrão da Groq caso não esteja configurado no .env
MODELO_PADRAO_GROQ = "openai/gpt-oss-20b"

# Prompt de sistema para orientar a inteligência artificial da Groq na análise documental
PROMPT_SISTEMA = (
    "Você é o assistente de inteligência documental do sistema HEMADA.\n"
    "Sua função é ler o texto extraído de um documento e produzir uma análise estruturada, "
    "objetiva e estritamente factual.\n\n"
    "REGRAS OBRIGATÓRIAS:\n"
    "1. Baseie-se ÚNICA E EXCLUSIVAMENTE nas informações presentes no texto do documento.\n"
    "2. NUNCA invente, presuma ou deduza nomes, datas, valores ou fatos que não estejam explícitos.\n"
    "3. Retorne EXCLUSIVAMENTE um único objeto JSON válido, sem texto antes ou depois e sem blocos markdown (```).\n"
    "4. Respeite exatamente os tipos: resumo_geral e assunto_principal devem ser strings; "
    "os demais 6 campos devem ser arrays JSON de strings (use [] se não houver itens).\n"
    "5. Seja conciso (até 4 frases no resumo_geral e até 10 itens objetivos por lista) para garantir JSON completo.\n\n"
    "ESTRUTURA OBRIGATÓRIA DO JSON:\n"
    "{\n"
    '  "resumo_geral": "Resumo objetivo do conteúdo desta seção ou documento",\n'
    '  "assunto_principal": "Tema central do documento",\n'
    '  "informacoes_importantes": ["Ponto importante 1"],\n'
    '  "datas_identificadas": ["Data encontrada com contexto"],\n'
    '  "valores_monetarios": ["Valor encontrado com contexto"],\n'
    '  "pessoas_e_empresas": ["Nome da pessoa ou empresa citada"],\n'
    '  "pendencias": ["Pendência ou obrigação identificada"],\n'
    '  "pontos_de_atencao": ["Alerta, risco ou ponto de atenção identificado"]\n'
    "}"
)

CAMPOS_OBRIGATORIOS = [
    "resumo_geral",
    "assunto_principal",
    "informacoes_importantes",
    "datas_identificadas",
    "valores_monetarios",
    "pessoas_e_empresas",
    "pendencias",
    "pontos_de_atencao"
]

VALORES_VAZIOS_IGNORADOS = {
    "não identificado no documento",
    "não identificado no documento.",
    "não identificado",
    "não informado",
    "nenhum",
    "nenhuma",
    "n/a",
    ""
}


def sanitizar_mensagem_segura(texto: str) -> str:
    """Remove fragmentos de chaves da Groq (gsk_...) ou tokens Bearer de logs e mensagens."""
    if not texto:
        return ""
    limpo = re.sub(r"gsk_[A-Za-z0-9_\-]+", "[CHAVE_OCULTA]", str(texto))
    limpo = re.sub(r"Bearer\s+[A-Za-z0-9_\-\.]+", "Bearer [OCULTO]", limpo, flags=re.IGNORECASE)
    return limpo.strip()


def validar_arquivo_pdf(nome_arquivo: str, conteudo: bytes) -> None:
    """
    Valida as regras de segurança e formato do arquivo:
    - Extensão deve ser .pdf
    - Não pode ser vazio (0 bytes)
    - Não pode exceder 10 MB
    - Deve conter a assinatura mágica de cabeçalho do padrão PDF (%PDF-)
    """
    if not nome_arquivo or not nome_arquivo.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=400,
            detail="Formato de arquivo inválido. Apenas arquivos PDF (.pdf) são aceitos."
        )

    tamanho = len(conteudo)
    if tamanho == 0:
        raise HTTPException(
            status_code=400,
            detail="O arquivo enviado está vazio (0 bytes)."
        )

    if tamanho > TAMANHO_MAXIMO_BYTES:
        raise HTTPException(
            status_code=400,
            detail="O arquivo excede o limite máximo permitido de 10 MB."
        )

    if not conteudo.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=400,
            detail="O arquivo enviado não é um documento PDF válido ou está corrompido."
        )


def extrair_texto_pdf(conteudo: bytes) -> tuple[str, int]:
    """
    Abre o PDF em memória utilizando PyMuPDF, percorre todas as páginas
    e extrai o conteúdo de texto.
    Retorna uma tupla contendo (texto_completo, total_paginas).
    """
    try:
        doc_pdf = pymupdf.open(stream=conteudo, filetype="pdf")
    except Exception as erro:
        raise HTTPException(
            status_code=400,
            detail=f"Não foi possível abrir o PDF. Arquivo ilegível ou corrompido: {str(erro)}"
        )

    total_paginas = len(doc_pdf)
    if total_paginas == 0:
        doc_pdf.close()
        raise HTTPException(
            status_code=400,
            detail="O arquivo PDF não possui páginas."
        )

    textos_das_paginas = []
    try:
        for pagina in doc_pdf:
            texto = pagina.get_text()
            if texto:
                textos_das_paginas.append(texto.strip())
    except Exception as erro:
        doc_pdf.close()
        raise HTTPException(
            status_code=400,
            detail=f"Erro durante a extração de páginas do PDF: {str(erro)}"
        )
    finally:
        doc_pdf.close()

    texto_completo = "\n\n".join(textos_das_paginas).strip()

    if not texto_completo:
        raise HTTPException(
            status_code=400,
            detail="O documento PDF não contém texto selecionável. Documentos escaneados ou baseados apenas em imagem não são suportados nesta versão."
        )

    return texto_completo, total_paginas


def _quebrar_linha_longa(linha: str, tamanho_maximo: int) -> list[str]:
    """Divide uma linha maior que `tamanho_maximo` respeitando espaços entre palavras."""
    if len(linha) <= tamanho_maximo:
        return [linha]

    pedacos = []
    palavras = linha.split(" ")
    atual = []
    tam_atual = 0

    for palavra in palavras:
        if len(palavra) > tamanho_maximo:
            if atual:
                pedacos.append(" ".join(atual).strip())
                atual = []
                tam_atual = 0
            for i in range(0, len(palavra), tamanho_maximo):
                pedacos.append(palavra[i:i + tamanho_maximo])
            continue

        adicional = len(palavra) + (1 if atual else 0)
        if tam_atual + adicional > tamanho_maximo and atual:
            pedacos.append(" ".join(atual).strip())
            atual = [palavra]
            tam_atual = len(palavra)
        else:
            atual.append(palavra)
            tam_atual += adicional

    if atual:
        pedacos.append(" ".join(atual).strip())

    return [p for p in pedacos if p]


def dividir_texto_em_partes(texto: str, tamanho_maximo: int = LIMITE_CARACTERES_PARTE) -> list[str]:
    """
    Divide um texto longo em blocos menores (chunks) de até `tamanho_maximo` caracteres,
    respeitando as quebras de parágrafo, linhas e palavras para não cortar frases no meio.
    """
    texto = texto.strip()
    if len(texto) <= tamanho_maximo:
        return [texto]

    paragrafos = texto.split("\n\n")
    partes = []
    bloco_atual = []
    tamanho_atual = 0

    for paragrafo in paragrafos:
        tam_paragrafo = len(paragrafo)

        # Se um único parágrafo for maior que o limite, quebra linha por linha (e palavras se necessário)
        if tam_paragrafo > tamanho_maximo:
            if bloco_atual:
                sobra = "\n\n".join(bloco_atual).strip()
                if sobra:
                    partes.append(sobra)
                bloco_atual = []
                tamanho_atual = 0

            linhas = paragrafo.split("\n")
            for linha in linhas:
                for sublinha in _quebrar_linha_longa(linha, tamanho_maximo):
                    tam_sub = len(sublinha)
                    adicional = tam_sub + (1 if bloco_atual else 0)
                    if tamanho_atual + adicional > tamanho_maximo and bloco_atual:
                        partes.append("\n".join(bloco_atual).strip())
                        bloco_atual = [sublinha]
                        tamanho_atual = tam_sub
                    else:
                        bloco_atual.append(sublinha)
                        tamanho_atual += adicional
        elif tamanho_atual + tam_paragrafo + (2 if bloco_atual else 0) > tamanho_maximo and bloco_atual:
            partes.append("\n\n".join(bloco_atual).strip())
            bloco_atual = [paragrafo]
            tamanho_atual = tam_paragrafo
        else:
            adicional = tam_paragrafo + (2 if bloco_atual else 0)
            bloco_atual.append(paragrafo)
            tamanho_atual += adicional

    if bloco_atual:
        sobra = "\n\n".join(bloco_atual).strip()
        if sobra:
            partes.append(sobra)

    return partes if partes else [texto]


def extrair_tempo_espera_groq(resposta: requests.Response, tentativa: int) -> float:
    """
    Identifica o tempo em segundos que o sistema deve aguardar antes de reenviar
    a requisição após receber um código HTTP 429 (Rate Limit).
    Consulta cabeçalhos oficiais (retry-after, x-ratelimit-reset-tokens) e a mensagem de erro.
    """
    # 1. Tenta obter pelo cabeçalho padrão 'retry-after'
    retry_after = resposta.headers.get("retry-after")
    if retry_after:
        try:
            return min(max(float(retry_after) + 0.5, 1.0), 15.0)
        except ValueError:
            pass

    # 2. Tenta obter pelo cabeçalho 'x-ratelimit-reset-tokens' da Groq (ex: '3.4s' ou '800ms')
    reset_tokens = resposta.headers.get("x-ratelimit-reset-tokens")
    if reset_tokens:
        try:
            if reset_tokens.endswith("ms"):
                return min(max(float(reset_tokens[:-2]) / 1000.0 + 0.5, 1.0), 15.0)
            elif reset_tokens.endswith("s"):
                return min(max(float(reset_tokens[:-1]) + 0.5, 1.0), 15.0)
        except ValueError:
            pass

    # 3. Tenta extrair da mensagem de erro JSON (ex: "Please try again in 4.25s.")
    try:
        dados = resposta.json()
        if isinstance(dados, dict) and "error" in dados:
            mensagem = str(dados["error"].get("message", ""))
            match = re.search(r"try again in ([0-9\.]+)s", mensagem, re.IGNORECASE)
            if match:
                return min(max(float(match.group(1)) + 0.5, 1.0), 15.0)
    except Exception:
        pass

    # 4. Fallback: espera progressiva baseada no número da tentativa
    return min(TEMPO_ESPERA_PADRAO_RETRY * tentativa, 10.0)


def _extrair_erro_groq_seguro(resposta: requests.Response) -> tuple[str, str]:
    """Extrai (codigo_erro, mensagem_sanitizada) de uma resposta de erro da Groq sem vazar chaves."""
    codigo = ""
    mensagem = ""
    try:
        dados_erro = resposta.json()
        if isinstance(dados_erro, dict) and isinstance(dados_erro.get("error"), dict):
            codigo = sanitizar_mensagem_segura(str(dados_erro["error"].get("code", "")))
            mensagem = sanitizar_mensagem_segura(str(dados_erro["error"].get("message", "")))
    except Exception:
        pass
    return codigo, mensagem


def tratar_erro_resposta_groq(resposta: requests.Response) -> None:
    """
    Trata erros HTTP retornados pela API da Groq de forma transparente e segura,
    informando o código exato e a causa sem expor credenciais ou chaves de API.
    """
    status = resposta.status_code
    codigo_erro, mensagem_detalhe = _extrair_erro_groq_seguro(resposta)

    if status == 400:
        if codigo_erro == "json_validate_failed" or "validate json" in mensagem_detalhe.lower():
            raise HTTPException(
                status_code=400,
                detail=(
                    "A API da Groq não conseguiu validar o JSON estruturado para este trecho do documento (Erro 400). "
                    "Tente novamente ou divida o documento em partes menores."
                )
            )
        detalhe_400 = "A API da Groq recusou a requisição (Erro 400)."
        if mensagem_detalhe:
            detalhe_400 += f" Causa: {mensagem_detalhe}"
        raise HTTPException(status_code=400, detail=detalhe_400)

    if status == 401:
        raise HTTPException(
            status_code=401,
            detail="Falha de autenticação na API da Groq (Erro 401). Verifique se a chave API_KEY no arquivo .env está correta."
        )
    elif status == 403:
        raise HTTPException(
            status_code=403,
            detail="Acesso negado pela API da Groq (Erro 403). Verifique as permissões da sua conta ou da chave de API."
        )
    elif status == 404:
        raise HTTPException(
            status_code=404,
            detail="O modelo de inteligência artificial configurado não foi encontrado na Groq (Erro 404). Verifique a variável GROQ_MODEL no .env."
        )
    elif status == 413:
        raise HTTPException(
            status_code=413,
            detail="O documento ou lote de texto enviado é muito extenso e ultrapassou o limite de processamento da API da Groq (Erro 413). O sistema processa em partes, mas o volume de texto excedeu a capacidade do modelo."
        )
    elif status == 429:
        raise HTTPException(
            status_code=429,
            detail="A inteligência artificial atingiu o limite temporário de processamento por minuto da Groq (8.000 tokens/min). O sistema realizou tentativas automáticas de espera, mas a cota permaneceu ocupada. Por favor, aguarde cerca de 30 segundos e envie o arquivo novamente."
        )
    elif status in (500, 503):
        raise HTTPException(
            status_code=503,
            detail=f"Os servidores da inteligência artificial estão temporariamente indisponíveis ou instáveis (Erro {status}). Tente novamente em alguns instantes."
        )

    detalhe_final = f"A API da Groq retornou o código de erro {status}."
    if mensagem_detalhe:
        detalhe_final += f" Causa: {mensagem_detalhe}"

    raise HTTPException(status_code=502, detail=detalhe_final)


def extrair_objeto_json(conteudo_bruto: str) -> dict:
    """
    Faz o parsing seguro do texto retornado pela IA para um objeto JSON (dict),
    removendo eventuais cercas markdown ou textos periféricos.
    """
    if not isinstance(conteudo_bruto, str) or not conteudo_bruto.strip():
        raise ValueError("Conteúdo retornado pela IA está vazio.")

    texto = conteudo_bruto.strip()

    # Remove eventuais blocos ```json ... ``` ou ``` ... ```
    if texto.startswith("```"):
        texto = re.sub(r"^```(?:json)?\s*", "", texto, flags=re.IGNORECASE)
        texto = re.sub(r"\s*```$", "", texto).strip()

    try:
        dados = json.loads(texto)
    except json.JSONDecodeError:
        inicio = texto.find("{")
        fim = texto.rfind("}")
        if inicio == -1 or fim <= inicio:
            raise ValueError("Não foi encontrado um objeto JSON válido na resposta.")
        dados = json.loads(texto[inicio:fim + 1])

    if not isinstance(dados, dict):
        raise ValueError("A resposta JSON não é um objeto chave-valor válido.")

    return dados


def validar_e_normalizar_analise(analise_bruta: dict) -> dict:
    """
    Valida que o dicionário contém a estrutura documental esperada e normaliza
    os tipos das oito categorias obrigatórias antes da consolidação ou gravação.
    """
    if not isinstance(analise_bruta, dict):
        raise ValueError("Estrutura de análise inválida (esperado dicionário).")

    if not any(campo in analise_bruta for campo in CAMPOS_OBRIGATORIOS):
        raise ValueError("O JSON retornado pela IA não contém nenhuma das oito categorias esperadas.")

    normalizada = {}

    for campo in ("resumo_geral", "assunto_principal"):
        valor = analise_bruta.get(campo)
        if isinstance(valor, list):
            itens = [str(v).strip() for v in valor if str(v).strip()]
            texto = " ".join(itens).strip()
        elif isinstance(valor, dict):
            texto = "; ".join(f"{k}: {v}" for k, v in valor.items() if str(v).strip()).strip()
        elif valor is None:
            texto = ""
        else:
            texto = str(valor).strip()

        normalizada[campo] = texto if texto else "Não identificado no documento."

    for campo in CAMPOS_OBRIGATORIOS:
        if campo in ("resumo_geral", "assunto_principal"):
            continue
        valor = analise_bruta.get(campo)
        lista_limpa = []
        if isinstance(valor, list):
            for item in valor:
                s = str(item).strip()
                if s and s.lower() not in VALORES_VAZIOS_IGNORADOS:
                    lista_limpa.append(s)
        elif isinstance(valor, dict):
            for k, v in valor.items():
                s = f"{k}: {v}".strip()
                if s and s.lower() not in VALORES_VAZIOS_IGNORADOS:
                    lista_limpa.append(s)
        elif isinstance(valor, str):
            s = valor.strip()
            if s and s.lower() not in VALORES_VAZIOS_IGNORADOS:
                lista_limpa.append(s)
        elif valor is not None:
            s = str(valor).strip()
            if s and s.lower() not in VALORES_VAZIOS_IGNORADOS:
                lista_limpa.append(s)

        normalizada[campo] = lista_limpa

    return normalizada


def enviar_requisicao_groq(payload: dict, chave_api: str) -> dict:
    """
    Envia a requisição HTTP POST para a API da Groq com timeout configurado.
    Implementa retry automático com espera progressiva para erro HTTP 429 (Rate Limit)
    e timeout. Valida integridade, completude e schema do JSON retornado.
    """
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {chave_api}",
        "Content-Type": "application/json"
    }

    ultima_resposta = None

    for tentativa in range(1, MAXIMO_TENTATIVAS_RETRY + 1):
        try:
            resposta = requests.post(url, headers=headers, json=payload, timeout=30)
            ultima_resposta = resposta
        except requests.exceptions.Timeout:
            logger.warning("Timeout (30s) na comunicação com a Groq (tentativa %s/%s).", tentativa, MAXIMO_TENTATIVAS_RETRY)
            if tentativa == MAXIMO_TENTATIVAS_RETRY:
                raise HTTPException(
                    status_code=504,
                    detail="Tempo limite esgotado ao aguardar resposta da inteligência artificial (Timeout de 30s)."
                )
            time.sleep(2.0)
            continue
        except requests.exceptions.ConnectionError:
            logger.error("Falha de conexão com os servidores da Groq.")
            raise HTTPException(
                status_code=502,
                detail="Falha de conexão com os servidores da Groq. Verifique sua conexão com a internet."
            )
        except requests.exceptions.RequestException as erro:
            msg_segura = sanitizar_mensagem_segura(str(erro))
            logger.error("Erro RequestException na chamada à Groq: %s", msg_segura)
            raise HTTPException(
                status_code=502,
                detail=f"Erro de comunicação com a Groq durante a requisição: {msg_segura}"
            )

        # Se for sucesso (200), valida completude e estrutura JSON
        if resposta.status_code == 200:
            try:
                corpo = resposta.json()
                escolha = corpo["choices"][0]
                finish_reason = escolha.get("finish_reason") if isinstance(escolha, dict) else None
                if finish_reason == "length":
                    logger.warning("Resposta da Groq interrompida por limite de tokens (finish_reason=length).")
                    raise ValueError("Resposta da inteligência artificial veio incompleta (cortada pelo limite de tokens).")

                conteudo_bruto = escolha["message"]["content"]
                analise_bruta = extrair_objeto_json(conteudo_bruto)
                return validar_e_normalizar_analise(analise_bruta)
            except ValueError as erro_validacao:
                logger.warning("Resposta 200 com JSON inválido ou incompleto: %s", str(erro_validacao))
                raise HTTPException(
                    status_code=502,
                    detail=f"A inteligência artificial retornou uma resposta incompleta ou fora do formato JSON esperado ({str(erro_validacao)})."
                )
            except Exception:
                logger.warning("Falha ao interpretar envelope JSON da resposta 200 da Groq.")
                raise HTTPException(
                    status_code=502,
                    detail="A inteligência artificial retornou uma resposta em formato inválido (não foi possível converter para JSON)."
                )

        # Se for 429 (Rate Limit), aguarda o tempo informado pela Groq e tenta novamente
        if resposta.status_code == 429:
            logger.warning("Groq retornou HTTP 429 (tentativa %s/%s).", tentativa, MAXIMO_TENTATIVAS_RETRY)
            if tentativa < MAXIMO_TENTATIVAS_RETRY:
                tempo_espera = extrair_tempo_espera_groq(resposta, tentativa)
                time.sleep(tempo_espera)
                continue
            else:
                raise HTTPException(
                    status_code=429,
                    detail="A inteligência artificial atingiu o limite temporário de processamento por minuto da Groq (8.000 tokens/min). O sistema realizou tentativas automáticas de espera, mas a cota permaneceu ocupada. Por favor, aguarde cerca de 30 segundos e envie o arquivo novamente."
                )

        # Para outros erros que não são 429 (400, 401, 403, 404, 413, 500, 503)
        codigo_erro, msg_segura = _extrair_erro_groq_seguro(resposta)
        logger.warning("Groq retornou HTTP %s (code=%s): %s", resposta.status_code, codigo_erro, msg_segura)
        tratar_erro_resposta_groq(resposta)

    if ultima_resposta is not None:
        tratar_erro_resposta_groq(ultima_resposta)

    raise HTTPException(
        status_code=502,
        detail="Não foi possível obter resposta da inteligência artificial após múltiplas tentativas."
    )


def _montar_payload_groq(texto_parte: str, modelo_groq: str, comando_adicional: str = "",
                         indice: int = 1, total: int = 1, usar_response_format: bool = True,
                         reforco_concisao: bool = False) -> dict:
    """Monta o payload de requisição para a API da Groq."""
    if total > 1:
        mensagem_usuario = f"CONTEÚDO DO DOCUMENTO (SEÇÃO {indice} DE {total}):\n---\n{texto_parte}\n---"
    else:
        mensagem_usuario = f"CONTEÚDO DO DOCUMENTO:\n---\n{texto_parte}\n---"

    if comando_adicional and comando_adicional.strip():
        mensagem_usuario += f"\n\nINSTRUÇÃO ADICIONAL DO USUÁRIO:\n{comando_adicional.strip()}"

    if reforco_concisao:
        mensagem_usuario += (
            "\n\nREFORÇO DE FORMATO: Responda SOMENTE com o objeto JSON puro contendo as 8 chaves obrigatórias, "
            "sem markdown, com itens curtos e objetivos para não truncar o JSON."
        )

    payload = {
        "model": modelo_groq,
        "messages": [
            {"role": "system", "content": PROMPT_SISTEMA},
            {"role": "user", "content": mensagem_usuario}
        ],
        "temperature": 0.1,
        "max_completion_tokens": MAX_COMPLETION_TOKENS_GROQ
    }
    if usar_response_format:
        payload["response_format"] = {"type": "json_object"}

    return payload


def _analisar_bloco_com_tentativa_adicional(texto_parte: str, chave_api: str, modelo_groq: str,
                                            comando_adicional: str = "", indice: int = 1, total: int = 1) -> dict:
    """
    Executa a chamada principal com response_format=json_object e, em caso de erro 400
    ou JSON inválido/incompleto, realiza no máximo uma tentativa adicional controlada sem response_format.
    """
    payload_principal = _montar_payload_groq(
        texto_parte=texto_parte,
        modelo_groq=modelo_groq,
        comando_adicional=comando_adicional,
        indice=indice,
        total=total,
        usar_response_format=True,
        reforco_concisao=False
    )

    try:
        return enviar_requisicao_groq(payload_principal, chave_api)
    except HTTPException as erro:
        erro_recuperavel_json = (
            erro.status_code == 400 and "json" in str(erro.detail).lower()
        ) or (
            erro.status_code == 502 and "json" in str(erro.detail).lower()
        )
        if not erro_recuperavel_json:
            raise

        logger.info(
            "Tentativa adicional controlada no bloco %s/%s após falha de JSON (%s).",
            indice, total, erro.status_code
        )
        payload_fallback = _montar_payload_groq(
            texto_parte=texto_parte,
            modelo_groq=modelo_groq,
            comando_adicional=comando_adicional,
            indice=indice,
            total=total,
            usar_response_format=False,
            reforco_concisao=True
        )
        return enviar_requisicao_groq(payload_fallback, chave_api)


def analisar_parte_com_ia(texto_parte: str, chave_api: str, modelo_groq: str,
                          comando_adicional: str = "", indice: int = 1, total: int = 1) -> dict:
    """
    Analisa um bloco específico de texto enviando-o à Groq.
    Possui tentativa adicional controlada para JSON inválido/400 e, se o bloco for extenso,
    um único nível de subdivisão em duas partes antes de reportar erro.
    """
    try:
        analise_json = _analisar_bloco_com_tentativa_adicional(
            texto_parte=texto_parte,
            chave_api=chave_api,
            modelo_groq=modelo_groq,
            comando_adicional=comando_adicional,
            indice=indice,
            total=total
        )
        return validar_e_normalizar_analise(analise_json)
    except HTTPException as erro:
        erro_recuperavel = (
            erro.status_code == 400 and "json" in str(erro.detail).lower()
        ) or (
            erro.status_code == 502 and "json" in str(erro.detail).lower()
        )
        if not erro_recuperavel or len(texto_parte) <= LIMITE_MINIMO_SUBDIVISAO:
            raise

        # Última alternativa controlada: subdividir este bloco em 2 metades uma única vez
        metade = max(len(texto_parte) // 2, LIMITE_MINIMO_SUBDIVISAO // 2)
        subpartes = dividir_texto_em_partes(texto_parte, tamanho_maximo=metade)
        if len(subpartes) <= 1:
            raise

        logger.info(
            "Subdividindo bloco %s/%s em %s sub-blocos após persistência de erro JSON.",
            indice, total, len(subpartes)
        )
        resultados_sub = []
        for sub_idx, subparte in enumerate(subpartes[:2], start=1):
            res_sub = _analisar_bloco_com_tentativa_adicional(
                texto_parte=subparte,
                chave_api=chave_api,
                modelo_groq=modelo_groq,
                comando_adicional=comando_adicional,
                indice=indice,
                total=total
            )
            resultados_sub.append(validar_e_normalizar_analise(res_sub))
            if sub_idx == 1 and len(subpartes) > 1:
                time.sleep(min(PAUSA_ENTRE_PARTES_SEGUNDOS, 1.5))

        return consolidar_analises_em_python(resultados_sub)


def consolidar_listas(analises_parciais: list[dict], campo: str) -> list:
    """
    Une itens de lista de múltiplas análises parciais em Python puro (custo zero de tokens na IA),
    removendo duplicatas e preservando integralmente todas as informações relevantes.
    """
    itens_consolidados = []
    itens_vistos = set()

    for analise in analises_parciais:
        valores = analise.get(campo, [])
        if isinstance(valores, list):
            for v in valores:
                v_limpo = str(v).strip()
                v_lower = v_limpo.lower()
                if v_limpo and v_lower not in VALORES_VAZIOS_IGNORADOS and v_lower not in itens_vistos:
                    itens_consolidados.append(v_limpo)
                    itens_vistos.add(v_lower)
        elif isinstance(valores, str) and valores.strip():
            v_limpo = valores.strip()
            v_lower = v_limpo.lower()
            if v_lower not in VALORES_VAZIOS_IGNORADOS and v_lower not in itens_vistos:
                itens_consolidados.append(v_limpo)
                itens_vistos.add(v_lower)

    return itens_consolidados if itens_consolidados else ["Não identificado no documento"]


def consolidar_analises_em_python(analises_parciais: list[dict]) -> dict:
    """
    Consolida as análises de múltiplas partes de um documento longo em Python,
    evitando chamadas adicionais à IA para poupar a cota de tokens por minuto (TPM).
    Garante a integridade total das oito categorias documentais sem perder informações.
    """
    if len(analises_parciais) == 1:
        return validar_e_normalizar_analise(analises_parciais[0])

    # Consolida os assuntos principais identificados
    assuntos_encontrados = []
    for p in analises_parciais:
        assunto = str(p.get("assunto_principal", "")).strip()
        if assunto and assunto.lower() not in VALORES_VAZIOS_IGNORADOS and assunto not in assuntos_encontrados:
            assuntos_encontrados.append(assunto)

    assunto_final = " / ".join(assuntos_encontrados) if assuntos_encontrados else "Documento Extenso"

    # Consolida os resumos parciais em uma narrativa fluida e sequencial
    resumos_validos = []
    for i, p in enumerate(analises_parciais, start=1):
        resumo = str(p.get("resumo_geral", "")).strip()
        if resumo and resumo.lower() not in VALORES_VAZIOS_IGNORADOS:
            if len(analises_parciais) > 1 and not resumo.lower().startswith(f"seção {i}"):
                resumos_validos.append(f"[Parte {i}] {resumo}")
            else:
                resumos_validos.append(resumo)

    resumo_final = " ".join(resumos_validos) if resumos_validos else "Não identificado no documento."

    # Consolida as 6 categorias de listas sem descartar nada
    analise_consolidada = {
        "resumo_geral": resumo_final,
        "assunto_principal": assunto_final,
        "informacoes_importantes": consolidar_listas(analises_parciais, "informacoes_importantes"),
        "datas_identificadas": consolidar_listas(analises_parciais, "datas_identificadas"),
        "valores_monetarios": consolidar_listas(analises_parciais, "valores_monetarios"),
        "pessoas_e_empresas": consolidar_listas(analises_parciais, "pessoas_e_empresas"),
        "pendencias": consolidar_listas(analises_parciais, "pendencias"),
        "pontos_de_atencao": consolidar_listas(analises_parciais, "pontos_de_atencao")
    }

    return analise_consolidada


def analisar_documento_com_ia_detalhado(texto_documento: str, comando_adicional: str = "") -> tuple[dict, dict]:
    """
    Orquestra a análise com IA preservando resultados de blocos já processados caso ocorra falha
    em um bloco posterior. Retorna (analise_consolidada, metadados_execucao).
    """
    chave_api = os.getenv("API_KEY")
    if not chave_api:
        raise HTTPException(
            status_code=500,
            detail="Chave de API da Groq não configurada no servidor (.env)."
        )

    modelo_groq = os.getenv("GROQ_MODEL") or MODELO_PADRAO_GROQ
    partes = dividir_texto_em_partes(texto_documento, LIMITE_CARACTERES_PARTE)
    total_partes = len(partes)

    logger.info(
        "Iniciando análise documental: %s caracteres, %s bloco(s), modelo=%s.",
        len(texto_documento), total_partes, modelo_groq
    )

    if total_partes == 1:
        analise = analisar_parte_com_ia(partes[0], chave_api, modelo_groq, comando_adicional, 1, 1)
        return analise, {
            "processamento_parcial": False,
            "blocos_processados": 1,
            "blocos_totais": 1,
            "aviso": None
        }

    analises_parciais = []
    blocos_processados = 0
    erro_interrupcao = None

    for indice, parte in enumerate(partes, start=1):
        try:
            logger.info("Processando bloco %s/%s (%s caracteres).", indice, total_partes, len(parte))
            analise_parte = analisar_parte_com_ia(
                texto_parte=parte,
                chave_api=chave_api,
                modelo_groq=modelo_groq,
                comando_adicional=comando_adicional,
                indice=indice,
                total=total_partes
            )
            analises_parciais.append(analise_parte)
            blocos_processados += 1
        except HTTPException as erro:
            # Erros de credencial/modelo inválidos devem abortar imediatamente
            if erro.status_code in (401, 403, 404, 500) or not analises_parciais:
                raise

            logger.error(
                "Falha no bloco %s/%s (HTTP %s). Preservando %s bloco(s) já processado(s).",
                indice, total_partes, erro.status_code, len(analises_parciais)
            )
            erro_interrupcao = erro
            # Em falha isolada de bloco 400 (JSON), continua tentando os blocos restantes;
            # em 429/502/503/504/413 interrompe para não saturar a API, preservando o que já foi obtido.
            if erro.status_code != 400:
                break

        if indice < total_partes:
            time.sleep(PAUSA_ENTRE_PARTES_SEGUNDOS)

    analise_final = consolidar_analises_em_python(analises_parciais)

    processamento_parcial = blocos_processados < total_partes
    aviso = None
    if processamento_parcial:
        motivo = erro_interrupcao.detail if erro_interrupcao else "Falha em parte dos blocos."
        aviso = (
            f"Processamento parcial: {blocos_processados} de {total_partes} blocos foram analisados e salvos. "
            f"Motivo da interrupção nos demais blocos: {motivo}"
        )
        pontos = list(analise_final.get("pontos_de_atencao") or [])
        if pontos == ["Não identificado no documento"]:
            pontos = []
        pontos.append(aviso)
        analise_final["pontos_de_atencao"] = pontos

    return analise_final, {
        "processamento_parcial": processamento_parcial,
        "blocos_processados": blocos_processados,
        "blocos_totais": total_partes,
        "aviso": aviso
    }


def analisar_documento_com_ia(texto_documento: str, comando_adicional: str = "") -> dict:
    """
    Orquestra a análise com inteligência artificial e retorna o dicionário consolidado
    com as oito categorias documentais obrigatórias.
    """
    analise, _ = analisar_documento_com_ia_detalhado(texto_documento, comando_adicional=comando_adicional)
    return analise


def formatar_analise_para_texto(analise: dict) -> str:
    """
    Converte o dicionário de análise estruturada em um texto limpo e legível,
    ideal para visualização nos cards do front-end e armazenamento no banco.
    """
    linhas = []

    resumo = analise.get("resumo_geral") or "Não identificado no documento."
    linhas.append(f"📋 RESUMO GERAL:\n{resumo}\n")

    assunto = analise.get("assunto_principal") or "Não identificado no documento."
    linhas.append(f"📌 ASSUNTO PRINCIPAL:\n{assunto}\n")

    def formatar_itens(titulo: str, icone: str, itens) -> str:
        if not itens or itens == ["Não identificado no documento"] or itens == [""]:
            return f"{icone} {titulo}:\n• Nenhum item identificado no documento.\n"
        if isinstance(itens, list):
            validos = [f"• {str(i)}" for i in itens if str(i).strip()]
            return f"{icone} {titulo}:\n" + "\n".join(validos) + "\n" if validos else f"{icone} {titulo}:\n• Nenhum item identificado no documento.\n"
        return f"{icone} {titulo}:\n• {str(itens)}\n"

    linhas.append(formatar_itens("INFORMAÇÕES IMPORTANTES", "⭐", analise.get("informacoes_importantes")))
    linhas.append(formatar_itens("DATAS IDENTIFICADAS", "📅", analise.get("datas_identificadas")))
    linhas.append(formatar_itens("VALORES MONETÁRIOS", "💰", analise.get("valores_monetarios")))
    linhas.append(formatar_itens("PESSOAS E EMPRESAS", "👥", analise.get("pessoas_e_empresas")))
    linhas.append(formatar_itens("PENDÊNCIAS", "⚠️", analise.get("pendencias")))
    linhas.append(formatar_itens("PONTOS DE ATENÇÃO", "🔍", analise.get("pontos_de_atencao")))

    return "\n".join(linhas).strip()


def salvar_documento_no_banco(nome_arquivo: str, total_paginas: int, texto_extraido: str,
                            resposta_ia: str, usuario_id: int | None = None) -> int:
    """
    Persiste as informações do documento analisado na tabela SQLite com fechamento seguro de sessão.
    """
    banco = SessionLocal()
    try:
        novo_doc = Documento(
            nome_arquivo=nome_arquivo,
            total_paginas=total_paginas,
            texto_extraido=texto_extraido,
            resposta_ia=resposta_ia,
            usuario_id=usuario_id
        )
        banco.add(novo_doc)
        banco.commit()
        banco.refresh(novo_doc)
        return novo_doc.id
    finally:
        banco.close()


@upload.post("/uploads/")
def processar_pdf(arquivo: UploadFile = File(...), pergunta: str = Form(default=""),
                  usuario_atual: Usuario = Depends(obter_usuario_atual)):
    """
    Rota principal de upload e processamento do PDF:
    1. Garante usuário autenticado
    2. Lê e valida extensão, tamanho e integridade do arquivo
    3. Extrai texto das páginas com PyMuPDF
    4. Analisa conteúdo com a Groq (com divisão em partes, retry controlado e preservação de blocos)
    5. Formata a resposta para exibição
    6. Salva no banco de dados SQLite vinculado ao usuário
    7. Retorna dados estruturados para o front-end
    """
    # 1. Lê o conteúdo do arquivo
    conteudo_arquivo = arquivo.file.read()

    # 2. Valida o arquivo PDF
    validar_arquivo_pdf(arquivo.filename, conteudo_arquivo)

    # 3. Extrai o texto do PDF
    texto_completo, total_paginas = extrair_texto_pdf(conteudo_arquivo)

    # 4. Processa a análise com IA (suporta pequenos e grandes documentos)
    analise_estruturada, metadados = analisar_documento_com_ia_detalhado(
        texto_completo, comando_adicional=pergunta
    )

    # 5. Formata o texto para exibição
    texto_ia_formatado = formatar_analise_para_texto(analise_estruturada)

    # 6. Salva no banco SQLite vinculado ao proprietário
    id_gerado = salvar_documento_no_banco(
        nome_arquivo=arquivo.filename,
        total_paginas=total_paginas,
        texto_extraido=texto_completo,
        resposta_ia=texto_ia_formatado,
        usuario_id=usuario_atual.id
    )

    # 7. Retorna o resultado para o front-end
    return {
        "mensagem": "Sucesso parcial" if metadados["processamento_parcial"] else "Sucesso",
        "arquivo": arquivo.filename,
        "total_paginas": total_paginas,
        "resposta_ia": texto_ia_formatado,
        "analise_estruturada": analise_estruturada,
        "documento_id": id_gerado,
        "processamento_parcial": metadados["processamento_parcial"],
        "blocos_processados": metadados["blocos_processados"],
        "blocos_totais": metadados["blocos_totais"],
        "aviso": metadados["aviso"]
    }
