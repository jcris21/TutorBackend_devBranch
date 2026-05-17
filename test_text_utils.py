[build-system]
requires = ["setuptools>=68.0", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "ms-ai"
version = "0.1.0"
description = "MS AI service for Odoo Tutor Backend"
requires-python = ">=3.10"

dependencies = [
    "fastapi==0.112.0",
    "uvicorn[standard]==0.35.0",
    "python-dotenv==1.0.1",
    "langchain-openai==0.3.7",
    "langchain-core==0.3.40",
    "langgraph>=0.0.40",
    "chromadb==1.0.15",
    "pydantic>=2.10,<3.0",
    "pydantic-settings>=2.7,<3.0",

    "openai==1.59.6",
    "redis==5.0.8",
    "websockets==13.1",
    "psycopg[binary]>=3.2.0",
    "stagehand",
]

[project.optional-dependencies]
dev = [
    "black==23.7.0",
    "isort==5.12.0",
    "ruff==0.1.14",
    "pytest==7.4.0",
    "pytest-cov==4.1.0",
    "pre-commit==3.6.0",
    "watchfiles==0.21.0",
    "locust==2.32.3",
    "websocket-client==1.8.0",
    "pytest-asyncio==0.23.5",
    "pytest-mock==3.12.0",
]

[tool.isort]
profile = "black"