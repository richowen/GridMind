"""The Alembic migration chain must be a single straight line, or the backend won't start."""
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND = Path(__file__).resolve().parents[1]


def _scripts():
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    return ScriptDirectory.from_config(cfg)


def test_single_migration_head():
    assert len(_scripts().get_heads()) == 1


def test_revision_ids_are_unique():
    revisions = [f.read_text(encoding="utf-8") for f in (BACKEND / "alembic" / "versions").glob("*.py")]
    ids = [line.split("=")[1].strip().strip('"\'') for text in revisions
           for line in text.splitlines() if line.startswith("revision =")]
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
