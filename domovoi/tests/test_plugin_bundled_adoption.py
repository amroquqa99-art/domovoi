"""A plugin installed from a zip before Domovoi bundled it switches to the
bundled copy at boot (loader ``_adopt_bundled``), the owner's request of
2026-11-29 for Games and Cards.

The compliments fixture is installed through the real pipeline into a tmp
``installed/``; a copy in a tmp bundled root plays the checkout's
``plugins/<slug>``. Then a boot (``discover_and_load_all``) decides:

* bundled version >= installed (semver, so 1.10.0 beats 1.9.0): adopted,
  with the data, the migration ledger and the enabled state kept, only the
  newer migrations run, one INFO line, the old files moved to .previous;
* the zip newer: kept;
* a tombstone (the user uninstalled it): left alone, and an uninstall of
  such a zip install now leaves one;
* a dev registration: untouched;
* applied migrations the bundled copy doesn't carry: kept;
* no row at all (a fresh house): registered bundled, as before.
"""

from __future__ import annotations

import logging
import shutil
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text

from domovoi import bootstrap
from domovoi.db.session import engine
from domovoi.plugins_runtime import installer
from domovoi.plugins_runtime import loader as loader_mod
from domovoi.plugins_runtime import registry as reg
from domovoi.plugins_runtime.installer import (
    confirm_install,
    disable_plugin,
    enable_plugin,
    stage_zip,
    uninstall_plugin,
)
from domovoi.plugins_runtime.loader import LOADER
from domovoi.tests.conftest import requires_db
from domovoi.tests.test_plugin_installer import build_fixture_zip

# Postgres roles are server-wide: share a worker with the other modules
# that create or drop plugin roles (conftest.py).
pytestmark = [pytest.mark.asyncio, requires_db, pytest.mark.xdist_group("pg-roles")]

FIXTURE = Path(__file__).parent / "fixtures" / "compliments"
SLUG = "compliments"
SCHEMA = f"plugin_{SLUG}"
PKG = f"domovoi_plugin_{SLUG}"
V002 = "ALTER TABLE compliments_log ADD COLUMN mood TEXT;\n"


def _forget_imports() -> dict:
    ours = {n: m for n, m in sys.modules.items() if n == PKG or n.startswith(PKG + ".")}
    for name in ours:
        del sys.modules[name]
    return ours


@pytest_asyncio.fixture(autouse=True)
async def env(tmp_path: Path, monkeypatch):
    bootstrap.register_nvidia_dlls()
    roots = {k: tmp_path / k for k in ("staging", "installed", "data", "previous", "bundled")}
    for d in roots.values():
        d.mkdir()
    monkeypatch.setattr(installer, "staging_root", lambda: roots["staging"])
    monkeypatch.setattr(installer, "installed_root", lambda: roots["installed"])
    monkeypatch.setattr(installer, "data_root", lambda: roots["data"])
    monkeypatch.setattr(installer, "previous_root", lambda: roots["previous"])
    monkeypatch.setattr(loader_mod, "installed_root", lambda: roots["installed"])
    monkeypatch.setattr(loader_mod, "bundled_root", lambda: roots["bundled"])
    saved = _forget_imports()
    yield roots
    installer._STAGED.clear()
    await LOADER.shutdown()
    LOADER.pending_restart.clear()
    await reg.delete_plugin(SLUG)
    async with engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
    _forget_imports()
    sys.modules.update(saved)


def _bundle(roots: dict, version: str, *, v002: bool = False, v001: str | None = None) -> Path:
    """The checkout's copy of the plugin at ``version``."""
    home = roots["bundled"] / SLUG
    shutil.copytree(FIXTURE, home, ignore=shutil.ignore_patterns("__pycache__"))
    toml = home / "domovoi-plugin.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace('version = "1.0.0"', f'version = "{version}"'),
        encoding="utf-8",
    )
    if v001 is not None:
        (home / "migrations" / "V001__compliments_schema.sql").write_text(v001, encoding="utf-8")
    if v002:
        (home / "migrations" / "V002__mood.sql").write_text(V002, encoding="utf-8")
    return home


async def _install_zip(version: str, *, enabled: bool = True, source: str = "zip") -> None:
    """Installed from a zip (or GitHub) the way a house did before the
    bundle, then a restart: nothing imported yet."""
    staged = await stage_zip(build_fixture_zip(version=version), source_ref="compliments.zip")
    await confirm_install(staged.staged_id, load=False, enabled=enabled)
    if source != "zip":
        await reg.update_plugin(SLUG, install_source=source)
    _forget_imports()


async def _scalar(sql: str):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql))).scalar_one()


async def _ledger() -> dict[int, object]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            f'SELECT version, applied_at FROM "{SCHEMA}".schema_history ORDER BY version'
        ))).all()
    return {int(r[0]): r[1] for r in rows}


async def _boot() -> None:
    await LOADER.shutdown()
    _forget_imports()
    await LOADER.discover_and_load_all()


@pytest.mark.parametrize("source,said", [("zip", "a zip"), ("github", "GitHub")])
async def test_an_equal_bundled_version_takes_over(env, caplog, source, said) -> None:
    await _install_zip("1.0.0", source=source)
    old_dir = env["installed"] / SLUG
    assert old_dir.is_dir()
    async with engine.begin() as conn:
        await conn.execute(text(f"INSERT INTO {SCHEMA}.compliments_log (topic) VALUES ('hair')"))
    ledger_before = await _ledger()
    home = _bundle(env, "1.0.0")

    with caplog.at_level(logging.INFO, logger=loader_mod.__name__):
        await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None
    assert (row.bundled, row.install_source, row.source_ref) == (True, "bundled", None)
    assert row.install_dir == str(home.resolve())
    assert row.enabled and row.status == "ok"
    assert SLUG in LOADER.loaded
    assert str(LOADER.loaded[SLUG].install_dir) == str(home.resolve())
    # The data and the ledger are the same rows: nothing re-ran.
    assert await _scalar(f"SELECT count(*) FROM {SCHEMA}.compliments_log WHERE topic = 'hair'") == 1
    assert await _ledger() == ledger_before
    # One INFO line, in the owner's words.
    lines = [r.getMessage() for r in caplog.records if "using the bundled" in r.getMessage()]
    assert lines == [f"plugin {SLUG}: using the bundled 1.0.0 (was installed from {said}, 1.0.0)"]
    # The old files (code only) moved aside, not deleted; installed/ is clean.
    assert not old_dir.exists()
    assert (env["previous"] / f"{SLUG}-1.0.0" / "domovoi-plugin.toml").is_file()
    assert LOADER.unregistered_dirs == []

    # The next boot changes nothing.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=loader_mod.__name__):
        await _boot()
    assert not [r for r in caplog.records if "using the bundled" in r.getMessage()]
    again = await reg.get_plugin(SLUG)
    assert again is not None and again.updated_at == row.updated_at


async def test_a_newer_bundled_version_runs_only_its_new_migrations(env, caplog) -> None:
    """1.10.0 is newer than 1.9.0 (a string compare says otherwise); a
    disabled plugin stays disabled; V001 keeps its first applied_at."""
    await _install_zip("1.9.0", enabled=False)
    async with engine.begin() as conn:
        await conn.execute(text(f"INSERT INTO {SCHEMA}.compliments_log (topic) VALUES ('shoes')"))
    ledger_before = await _ledger()
    assert list(ledger_before) == [1]
    _bundle(env, "1.10.0", v002=True)

    with caplog.at_level(logging.INFO, logger=loader_mod.__name__):
        await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None and row.bundled and row.version == "1.10.0"
    assert not row.enabled and SLUG not in LOADER.loaded
    ledger = await _ledger()
    assert list(ledger) == [1, 2] and ledger[1] == ledger_before[1]
    assert await _scalar(
        f"SELECT count(*) FROM {SCHEMA}.compliments_log WHERE topic = 'shoes' AND mood IS NULL"
    ) == 1
    assert any(
        r.getMessage() == f"plugin {SLUG}: using the bundled 1.10.0 (was installed from a zip, 1.9.0)"
        for r in caplog.records
    )


async def test_a_newer_zip_is_kept(env, caplog) -> None:
    await _install_zip("1.10.0")
    _bundle(env, "1.9.0")
    before = await reg.get_plugin(SLUG)

    with caplog.at_level(logging.INFO, logger=loader_mod.__name__):
        await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None and not row.bundled and row.install_source == "zip"
    assert row.version == "1.10.0" and row.install_dir == before.install_dir
    assert (env["installed"] / SLUG).is_dir()
    assert SLUG in LOADER.loaded
    assert any("keeping the installed 1.10.0 (newer than the bundled 1.9.0)" in r.getMessage()
               for r in caplog.records)


async def test_an_uninstalled_zip_install_stays_uninstalled(env) -> None:
    """Uninstalling a zip install of a slug the checkout bundles leaves a
    tombstone, and the next boot neither adopts nor re-registers it."""
    await _install_zip("1.0.0")
    _bundle(env, "1.2.0")

    out = await uninstall_plugin(SLUG, data="keep")

    assert out["uninstalled"] is True
    assert not (env["installed"] / SLUG).exists()     # its files went
    tomb = await reg.get_plugin(SLUG)
    assert tomb is not None and tomb.status == "uninstalled" and not tomb.enabled
    await _boot()
    tomb = await reg.get_plugin(SLUG)
    assert tomb is not None and tomb.status == "uninstalled" and not tomb.bundled
    assert tomb.version == "1.0.0" and SLUG not in LOADER.loaded

    # "reinstall" on the Plugins page brings the bundled copy back, data kept.
    result = await enable_plugin(SLUG)
    assert result["enabled"] is True
    row = await reg.get_plugin(SLUG)
    assert row is not None and row.status == "ok" and row.bundled and row.enabled
    assert row.version == "1.2.0" and row.install_source == "bundled"
    assert SLUG in LOADER.loaded


async def test_a_tombstone_row_is_never_adopted(env) -> None:
    await _install_zip("1.0.0")
    await disable_plugin(SLUG)
    await reg.tombstone_plugin(SLUG)
    _bundle(env, "2.0.0")

    await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None and row.status == "uninstalled" and not row.bundled
    assert row.install_source == "zip" and row.version == "1.0.0"
    assert (env["installed"] / SLUG).is_dir()


async def test_a_dev_registration_is_untouched(env, tmp_path) -> None:
    work = tmp_path / "work" / SLUG
    shutil.copytree(FIXTURE, work, ignore=shutil.ignore_patterns("__pycache__"))
    from domovoi.plugins_runtime.manifest import parse_manifest

    manifest = parse_manifest((work / "domovoi-plugin.toml").read_text(encoding="utf-8"))
    await reg.insert_plugin(
        slug=SLUG, name="Compliments", version="1.0.0", publisher="tests", license="MIT",
        domovoi_api=manifest.domovoi_api, enabled=False, bundled=False,
        install_source="dev", source_ref=None, install_dir=str(work), manifest=manifest.raw,
    )
    _bundle(env, "2.0.0")

    await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None and not row.bundled and row.install_source == "dev"
    assert row.install_dir == str(work) and row.version == "1.0.0"
    assert (work / "domovoi-plugin.toml").is_file()


async def test_applied_migrations_the_bundle_lacks_keep_the_zip(env, caplog) -> None:
    """A bundled V001 that isn't the applied one would fail the catch-up
    after the switch; the installed copy stays instead."""
    await _install_zip("1.0.0")
    _bundle(env, "1.1.0", v001="CREATE TABLE compliments_log (id BIGSERIAL PRIMARY KEY);\n")

    with caplog.at_level(logging.WARNING, logger=loader_mod.__name__):
        await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None and not row.bundled and row.version == "1.0.0"
    assert SLUG in LOADER.loaded
    assert any("applied migration V001 is not the bundled 1.1.0's" in r.getMessage()
               for r in caplog.records)


async def test_a_fresh_house_gets_the_bundled_copy(env) -> None:
    home = _bundle(env, "1.0.0")

    await _boot()

    row = await reg.get_plugin(SLUG)
    assert row is not None and row.bundled and row.enabled
    assert row.install_source == "bundled" and row.install_dir == str(home.resolve())
    assert SLUG in LOADER.loaded
    assert list(await _ledger()) == [1]
