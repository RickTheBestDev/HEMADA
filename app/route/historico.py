from fastapi import APIRouter, Depends, HTTPException
from app.database import SessionLocal, Usuario
from app.model.documento import Documento
from app.auth import obter_usuario_atual

historico = APIRouter()


@historico.get("/historico/")
def listar_historico(usuario_atual: Usuario = Depends(obter_usuario_atual)):
    """Lista apenas os documentos pertencentes ao usuário autenticado."""
    banco = SessionLocal()
    try:
        documentos_salvos = (
            banco.query(Documento)
            .filter(Documento.usuario_id == usuario_atual.id)
            .all()
        )
        return documentos_salvos
    finally:
        banco.close()


@historico.get("/historico/{documento_id}")
def obter_documento(documento_id: int, usuario_atual: Usuario = Depends(obter_usuario_atual)):
    """Consulta um documento específico garantindo que pertence ao usuário autenticado."""
    banco = SessionLocal()
    try:
        documento = banco.query(Documento).filter(Documento.id == documento_id).first()
        if not documento:
            raise HTTPException(status_code=404, detail="Documento não encontrado.")
        if documento.usuario_id != usuario_atual.id:
            raise HTTPException(status_code=403, detail="Você não tem permissão para acessar este documento.")
        return documento
    finally:
        banco.close()


@historico.delete("/historico/{documento_id}")
def excluir_documento(documento_id: int, usuario_atual: Usuario = Depends(obter_usuario_atual)):
    """Exclui um documento específico somente se pertencer ao usuário autenticado."""
    banco = SessionLocal()
    try:
        documento = banco.query(Documento).filter(Documento.id == documento_id).first()
        if not documento:
            raise HTTPException(status_code=404, detail="Documento não encontrado.")
        if documento.usuario_id != usuario_atual.id:
            raise HTTPException(status_code=403, detail="Você não tem permissão para excluir este documento.")
        banco.delete(documento)
        banco.commit()
        return {"status": "Documento excluído com sucesso", "documento_id": documento_id}
    finally:
        banco.close()


@historico.delete("/limpar-historico/")
@historico.get("/limpar-historico/")
def apagar_historico(usuario_atual: Usuario = Depends(obter_usuario_atual)):
    """Apaga exclusivamente o histórico de documentos do usuário autenticado."""
    banco = SessionLocal()
    try:
        banco.query(Documento).filter(Documento.usuario_id == usuario_atual.id).delete()
        banco.commit()
        return {"status": "Histórico apagado"}
    finally:
        banco.close()