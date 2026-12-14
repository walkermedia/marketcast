import os

from marketcast import privs


def _fake_os(monkeypatch, euid=0, owner=(0, 0)):
    calls = {"chown": [], "ids": []}
    real_lstat, real_stat = os.lstat, os.stat

    class St:
        def __init__(self, st):
            self.st_uid, self.st_gid, self.st_mode = owner[0], owner[1], st.st_mode

    monkeypatch.setattr(os, "geteuid", lambda: euid, raising=False)
    monkeypatch.setattr(os, "lstat", lambda p: St(real_lstat(p)))
    monkeypatch.setattr(os, "stat", lambda p, **k: St(real_stat(p, **k)))
    monkeypatch.setattr(os, "lchown", lambda p, u, g: calls["chown"].append((p, u, g)), raising=False)
    monkeypatch.setattr(os, "setgroups", lambda g: calls["ids"].append(("groups", g)), raising=False)
    monkeypatch.setattr(os, "setgid", lambda g: calls["ids"].append(("gid", g)), raising=False)
    monkeypatch.setattr(os, "setuid", lambda u: calls["ids"].append(("uid", u)), raising=False)
    return calls


def _tree(tmp_path, monkeypatch):
    for d in ("config", "data", "hls", "media/kabc/legal_ids"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "media/kabc/legal_ids/id1.wav").write_bytes(b"x")
    monkeypatch.setenv("CONFIG", str(tmp_path / "config/station.yaml"))
    for k, d in (("DATA_DIR", "data"), ("HLS_DIR", "hls"), ("MEDIA_ROOT", "media")):
        monkeypatch.setenv(k, str(tmp_path / d))


def test_root_takes_folders_then_drops(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch)
    calls = _fake_os(monkeypatch, euid=0, owner=(0, 0))
    monkeypatch.setattr(os, "umask", lambda m: 0)
    privs.drop_root()
    chowned = {os.path.relpath(p, tmp_path) for p, u, g in calls["chown"]}
    assert {"config", "data", "hls", "media", os.path.join("media", "kabc", "legal_ids", "id1.wav")} <= chowned
    assert all((u, g) == (10001, 10001) for _, u, g in calls["chown"])
    # groups and gid must go before uid, or setgid would no longer be allowed
    assert calls["ids"] == [("groups", []), ("gid", 10001), ("uid", 10001)]


def test_media_not_walked_when_already_ours(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch)
    calls = _fake_os(monkeypatch, euid=0, owner=(10001, 10001))
    monkeypatch.setattr(os, "umask", lambda m: 0)
    privs.drop_root()
    assert calls["chown"] == []
    assert ("uid", 10001) in calls["ids"]


def test_not_root_does_nothing(tmp_path, monkeypatch):
    _tree(tmp_path, monkeypatch)
    calls = _fake_os(monkeypatch, euid=10001)
    privs.drop_root()
    assert calls == {"chown": [], "ids": []}


def test_chown_failure_is_reported_not_fatal(tmp_path, monkeypatch, caplog):
    _tree(tmp_path, monkeypatch)
    calls = _fake_os(monkeypatch, euid=0)
    monkeypatch.setattr(os, "umask", lambda m: 0)
    def deny(*a):
        raise PermissionError("selinux")
    monkeypatch.setattr(os, "lchown", deny, raising=False)
    privs.drop_root()
    assert "chcon" in caplog.text
    assert ("uid", 10001) in calls["ids"]
