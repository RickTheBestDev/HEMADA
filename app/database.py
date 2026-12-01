import os
from datetime import datetime, timezone
from sqlalchemy import create_engine, Column, Integer, String, DateTime, ForeignKey, text
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

# Define o caminho absoluto para a pasta 'data' dentro do projeto
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

# Garante que o banco seja sempre criado no caminho correto
DB_PATH = os.path.join(DATA_DIR, "banco.db")
DATABASE_URL = f"sqlite:///{DB_PATH}"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def agora_utc_naive() -> datetime:
    """Retorna data/hora UTC atual sem fuso para armazenamento compatível no SQLite."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Usuario(Base):
    __tablename__ = "usuarios"

    id = Column(Integer, primary_key=True, autoincrement=True)
    nome = Column(String(100), nullable=False)
    email = Column(String(100), unique=True, nullable=False)
    senha_hash = Column(String(255), nullable=False)
    data_cadastro = Column(DateTime, default=agora_utc_naive)

    documentos = relationship("Documento", back_populates="usuario")
    sessoes = relationship("Sessao", back_populates="usuario", cascade="all, delete-orphan")


class Sessao(Base):
    __tablename__ = "sessoes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    token_hash = Column(String(128), unique=True, index=True, nullable=False)
    usuario_id = Column(Integer, ForeignKey("usuarios.id", ondelete="CASCADE"), nullable=False, index=True)
    criado_em = Column(DateTime, default=agora_utc_naive, nullable=False)
    expira_em = Column(DateTime, nullable=False)

    usuario = relationship("Usuario", back_populates="sessoes")


def garantir_migracoes_seguras(target_engine=engine) -> None:
    """
    Aplica migrações incrementais seguras no SQLite existente sem apagar nem recriar tabelas.
    Preserva integralmente os documentos antigos (ficam com usuario_id = NULL).
    """
    Base.metadata.create_all(bind=target_engine)

    with target_engine.begin() as conexao:
        resultado = conexao.execute(text("PRAGMA table_info(documentos)")).fetchall()
        colunas_existentes = {linha[1] for linha in resultado}

        if "usuario_id" not in colunas_existentes:
            conexao.execute(text("ALTER TABLE documentos ADD COLUMN usuario_id INTEGER REFERENCES usuarios(id)"))

        if "data_criacao" not in colunas_existentes:
            conexao.execute(text("ALTER TABLE documentos ADD COLUMN data_criacao DATETIME"))
