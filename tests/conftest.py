from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Set before any application import: the suite must not call a paid model, read
# a developer's .env credentials, or touch a local development database.
_DATABASE_DIRECTORY = tempfile.TemporaryDirectory(prefix="supportsense-tests-")
os.environ.update(
    {
        "SUPPORTSENSE_ENV": "test",
        "SUPPORTSENSE_API_KEYS": (
            "dev-admin-key:demo-tenant:admin,"
            "dev-agent-key:demo-tenant:agent,"
            "dev-supervisor-key:demo-tenant:supervisor,"
            "other-tenant-key:other-tenant:admin"
        ),
        "SUPPORTSENSE_AGENT_LLM_PROVIDER": "off",
        "SUPPORTSENSE_EMBEDDING_PROVIDER": "local",
        "SUPPORTSENSE_RATE_LIMIT_PER_MINUTE": "100000",
        "DATABASE_URL": f"sqlite:///{Path(_DATABASE_DIRECTORY.name) / 'test.db'}",
        "CHROMA_URL": "",
        "REDIS_URL": "",
    }
)
# Tests check the environment-specific defaults of these two.
for _name in ("SUPPORTSENSE_TOOL_BACKEND", "SUPPORTSENSE_ROLLOUT_STAGE"):
    os.environ.pop(_name, None)

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from supportsense.database import SessionFactory, create_development_schema  # noqa: E402
from supportsense.db_models import AgentVersion  # noqa: E402


@pytest.fixture(autouse=True)
def isolate_active_agent_versions():
    """Prevent persisted local rollout configuration from leaking between tests."""
    create_development_schema()
    with SessionFactory() as session:
        previously_active = set(
            session.scalars(
                select(AgentVersion.id).where(AgentVersion.active.is_(True))
            ).all()
        )
        for version in session.scalars(select(AgentVersion)).all():
            version.active = False
        session.commit()

    yield

    with SessionFactory() as session:
        for version in session.scalars(select(AgentVersion)).all():
            version.active = version.id in previously_active
        session.commit()
