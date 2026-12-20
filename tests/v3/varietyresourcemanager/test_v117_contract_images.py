"""v1.17.0：契约集缺图/占位图后续可补，已有正式图保持保护。"""
import sys
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

import canonical as cn  # noqa: E402
from test_audit_fixes import _make_plugin  # noqa: E402


def _entry():
    return {
        "content_key": [4, 21, "", "加更"], "season": 0, "episode": 217,
        "title": "第4季 特别加更", "tmdb_episode_id": 8296427,
        "rel_path": "现在就出发 (2023)/Season 0/"
                    "现在就出发 - S00E217 - 第4季 特别加更.mkv",
        "title_locked": True, "contract_version": 1,
    }


def _setup(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    entry = _entry()
    contract = cn.new_contract(
        "sub35", [entry], sub_id=35, tmdb_id=231620, season=4,
        show="现在就出发", year="2023", version=1)
    plugin._data["canonical_contracts"] = {"sub35": contract}
    season0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    video = season0 / "现在就出发 - S00E217 - 第4季 特别加更.mkv"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_text("video", encoding="utf-8")
    video.with_suffix(".nfo").write_text(
        "<episodedetails><title>旧占位</title></episodedetails>",
        encoding="utf-8")
    plugin._data["tmdb_snapshots"] = {
        "231620:0": cn.build_tmdb_snapshot(
            231620, 0, [cn.TmdbEpisode(
                episode_number=217, name="第4季 特别加更", season_number=0,
                tmdb_episode_id=8296427, still_path="")])}
    core_mod = types.ModuleType("app.core")
    cfg = types.ModuleType("app.core.config")
    cfg.settings = types.SimpleNamespace(API_TOKEN="t", PORT=3003)
    core_mod.config = cfg
    sys.modules["app.core"] = core_mod
    sys.modules["app.core.config"] = cfg
    return module, plugin, contract, entry, video


class _Resp:
    status = 200

    def __init__(self, data):
        self._data = data

    def read(self, _n=-1):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_missing_image_refreshes_without_rewriting_nfo(monkeypatch, tmp_path):
    module, plugin, contract, entry, video = _setup(tmp_path)
    plugin._refresh_contract_still = (
        lambda e, tid: "/8eKhnB0mdeLHlKmGioTHNC5MJbd.jpg")
    called = []

    def fake_urlopen(req, timeout=0):
        called.append((req.full_url, timeout))
        return _Resp(b"JPEGDATA")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    record = {
        "sub_id": "sub35", "tmdb_id": "231620",
        "files": [{"dst": str(video),
                   "content_key": [4, 21, "", "加更"]}],
    }
    plugin._scrape_and_refresh(record)
    jpg = video.with_suffix(".jpg")
    assert jpg.read_bytes() == b"JPEGDATA"
    assert called and called[0][0].endswith("/8eKhnB0mdeLHlKmGioTHNC5MJbd.jpg")
    nfo = video.with_suffix(".nfo").read_text(encoding="utf-8")
    assert "<title>第4季 特别加更</title>" in nfo
    assert "<lockdata>true</lockdata>" in nfo
    # 同一版本再次运行：NFO 不重写，但已有正式图保持不变
    plugin._scrape_and_refresh(record)
    assert jpg.read_bytes() == b"JPEGDATA"


def test_placeholder_image_can_be_overwritten(monkeypatch, tmp_path):
    module, plugin, contract, entry, video = _setup(tmp_path)
    jpg = video.with_suffix(".jpg")
    jpg.write_bytes(b"PLACEHOLDER")
    plugin._data["image_placeholders"] = {str(jpg): True}
    still = tmp_path / "real.jpg"
    still.write_bytes(b"REAL")
    plugin._data["contract_stills"] = {"8296427": str(still)}
    assert plugin._ensure_contract_image(video, entry, "231620") is True
    assert jpg.read_bytes() == b"REAL"
    assert str(jpg) not in (plugin._data.get("image_placeholders") or {})


def test_existing_real_image_is_protected(monkeypatch, tmp_path):
    module, plugin, contract, entry, video = _setup(tmp_path)
    jpg = video.with_suffix(".jpg")
    jpg.write_bytes(b"KEEP")
    plugin._refresh_contract_still = (
        lambda e, tid: "/should-not-be-used.jpg")
    assert plugin._ensure_contract_image(video, entry, "231620") is False
    assert jpg.read_bytes() == b"KEEP"


def test_backfill_retries_missing_image_and_throttles(tmp_path):
    import time
    module, plugin, contract, entry, video = _setup(tmp_path)
    record = {
        "status": "organized", "sub_id": "sub35", "tmdb_id": "231620",
        "files": [{"dst": str(video),
                   "content_key": [4, 21, "", "加更"]}],
    }
    calls = []
    plugin._scrape_and_refresh = lambda rec: calls.append(rec)
    plugin._backfill_contract_images({"r1": record})
    assert calls == [record]
    # 同一天再次扫描：缺图重试被节流
    jpg = video.with_suffix(".jpg")
    plugin._data["contract_image_retry"] = {str(jpg): int(time.time())}
    plugin._backfill_contract_images({"r1": record})
    assert len(calls) == 1
    # 已有正式图：不再进入补图队列
    jpg.write_bytes(b"REAL")
    plugin._backfill_contract_images({"r1": record})
    assert len(calls) == 1


def test_refresh_contract_still_uses_single_episode_detail(tmp_path):
    module, plugin, contract, entry, video = _setup(tmp_path)
    calls = []

    class FakeApi:
        def get_tv_episode_detail(self, tmdb_id, season, episode):
            calls.append((tmdb_id, season, episode))
            return {"still_path": "/fresh.jpg"}

    mod = types.ModuleType("app.modules.themoviedb.tmdbapi")
    mod.TmdbApi = FakeApi
    sys.modules["app.modules"] = types.ModuleType("app.modules")
    sys.modules["app.modules.themoviedb"] = types.ModuleType(
        "app.modules.themoviedb")
    sys.modules["app.modules.themoviedb.tmdbapi"] = mod
    assert plugin._refresh_contract_still(entry, "231620") == "/fresh.jpg"
    assert calls == [(231620, 0, 217)]
    assert plugin._data["contract_stills"]["8296427"] == "/fresh.jpg"
