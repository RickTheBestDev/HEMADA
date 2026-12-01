from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from app.database import Base, agora_utc_naive


class Documento(Base):
    __tablename__ = "documentos"

    id = Column(Integer, primary_key=True, index=True)
    nome_arquivo = Column(String(255))
    total_paginas = Column(Integer)
    texto_extraido = Column(Text)
    resposta_ia = Column(Text)
    usuario_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True, index=True)
    data_criacao = Column(DateTime, default=agora_utc_naive)

    usuario = relationship("Usuario", back_populates="documentos")