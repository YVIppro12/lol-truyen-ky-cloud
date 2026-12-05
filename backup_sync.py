#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Công cụ đồng bộ Server Bundle & Auto-Backup MySQL lên Hugging Face Private Dataset (Git LFS 3 bước).
"""
import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HF_BASE = "https://huggingface.co"
BUNDLE_REMOTE = "lol_server_bundle.tar.gz"
DB_BACKUP_REMOTE = "lol_db_backup.sql.gz"
GAME_DBS = ["hp_account_head", "hp_game_head", "hp_gm_head", "hp_log_head"]


def get_hf_config():
    repo = os.environ.get("HF_REPO", "").strip()
    token = os.environ.get("HF_TOKEN", "").strip()
    return repo, token


def hf_request(url, method="GET", data=None, headers=None, timeout=180):
    hdrs = {"User-Agent": "lol-cloud-sync/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, dict(resp.headers), resp.read()


def upload_hf_lfs(local_path, remote_path, commit_message="Update LOL Cloud artifact"):
    repo, token = get_hf_config()
    if not repo or not token:
        raise RuntimeError("Thiếu biến môi trường HF_REPO hoặc HF_TOKEN")

    local_path = Path(local_path)
    size = local_path.stat().st_size
    h = hashlib.sha256()
    with open(local_path, "rb") as f:
        while True:
            b = f.read(1048576)
            if not b:
                break
            h.update(b)
    oid = h.hexdigest()

    sample_b64 = base64.b64encode(local_path.read_bytes()[:512]).decode("ascii")
    auth_hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    pre_url = f"{HF_BASE}/api/datasets/{repo}/preupload/main"
    hf_request(
        pre_url,
        method="POST",
        headers=auth_hdr,
        data=json.dumps({"files": [{"path": remote_path, "size": size, "sample": sample_b64}]}).encode("utf-8"),
    )

    lfs_url = f"{HF_BASE}/datasets/{repo}.git/info/lfs/objects/batch"
    _, _, batch_raw = hf_request(
        lfs_url,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/vnd.git-lfs+json",
            "Accept": "application/vnd.git-lfs+json",
        },
        data=json.dumps({"operation": "upload", "transfers": ["basic"], "objects": [{"oid": oid, "size": size}]}).encode("utf-8"),
    )
    batch = json.loads(batch_raw.decode("utf-8"))
    obj = batch["objects"][0]
    actions = obj.get("actions") or {}
    if "upload" in actions:
        up = actions["upload"]
        req = urllib.request.Request(up["href"], data=local_path.read_bytes(), headers=up.get("header", {}), method="PUT")
        with urllib.request.urlopen(req, timeout=600):
            pass
    if "verify" in actions:
        vf = actions["verify"]
        req = urllib.request.Request(
            vf["href"],
            data=json.dumps({"oid": oid, "size": size}).encode("utf-8"),
            headers={**vf.get("header", {}), "Content-Type": "application/vnd.git-lfs+json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120):
            pass

    commit_url = f"{HF_BASE}/api/datasets/{repo}/commit/main"
    ndjson = (
        json.dumps({"key": "header", "value": {"summary": commit_message}}) + "\n"
        + json.dumps({"key": "lfsFile", "value": {"path": remote_path, "algo": "sha256", "oid": oid, "size": size}})
        + "\n"
    ).encode("utf-8")
    hf_request(
        commit_url,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/x-ndjson"},
        data=ndjson,
    )
    print(f"[HF] Uploaded {remote_path} ({size} bytes) -> {repo}")


def download_hf_file(remote_path, dest_path):
    repo, token = get_hf_config()
    if not repo or not token:
        raise RuntimeError("Thiếu biến môi trường HF_REPO hoặc HF_TOKEN")
    url = f"{HF_BASE}/datasets/{repo}/resolve/main/{remote_path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "lol-cloud-sync/1.0"})
    tmp = str(dest_path) + ".part"
    with urllib.request.urlopen(req, timeout=600) as resp, open(tmp, "wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
    os.replace(tmp, dest_path)
    return os.path.getsize(dest_path)


def dump_via_mysql_cli(mysql_exe, out_sql_path):
    """Export all 4 databases (CREATE TABLE, binary-safe rows, Stored Procedures) using mysql.exe."""
    def run_q(sql):
        return subprocess.check_output(
            [str(mysql_exe), "-h127.0.0.1", "-P3306", "-uroot", "-p123456", "--default-character-set=utf8", "--raw", "-N", "-B", "-e", sql],
            encoding="utf-8",
            errors="replace",
        )

    parts = [
        "SET NAMES utf8;",
        "SET FOREIGN_KEY_CHECKS=0;",
        "SET SQL_MODE='NO_AUTO_VALUE_ON_ZERO';",
    ]
    for db in GAME_DBS:
        parts.append(f"CREATE DATABASE IF NOT EXISTS `{db}` DEFAULT CHARACTER SET utf8;")
        parts.append(f"USE `{db}`;")
        full_tbls = run_q(f"SHOW FULL TABLES FROM `{db}`;").splitlines()
        base_tables = []
        views = []
        for line in full_tbls:
            if not line.strip() or "\t" not in line:
                continue
            tname, ttype = line.split("\t", 1)
            tname = tname.strip()
            if ttype.strip().upper() == "VIEW":
                views.append(tname)
            else:
                base_tables.append(tname)

        for tbl in base_tables:
            ct = run_q(f"SHOW CREATE TABLE `{db}`.`{tbl}`;")
            create_stmt = ct.split("\t")[1].strip()
            parts.append(f"DROP TABLE IF EXISTS `{tbl}`;")
            parts.append(create_stmt + ";")

            cols_info = run_q(
                f"SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS "
                f"WHERE TABLE_SCHEMA='{db}' AND TABLE_NAME='{tbl}' ORDER BY ORDINAL_POSITION;"
            ).splitlines()
            col_names = []
            exprs = []
            for line in cols_info:
                if "\t" not in line:
                    continue
                cname, dtype = line.split("\t", 1)
                col_names.append(f"`{cname}`")
                dl = dtype.lower()
                if "blob" in dl or "binary" in dl:
                    exprs.append(f"IF(`{cname}` IS NULL,'NULL',IF(LENGTH(`{cname}`)=0,\"''\",CONCAT('0x',HEX(`{cname}`))))")
                else:
                    exprs.append(f"QUOTE(`{cname}`)")
            if col_names:
                cnt = int(run_q(f"SELECT COUNT(*) FROM `{db}`.`{tbl}`;").strip() or 0)
                if cnt > 0:
                    sel = "CONCAT('('," + ",',',".join(exprs) + ",')')"
                    rows = [r for r in run_q(f"SELECT {sel} FROM `{db}`.`{tbl}`;").splitlines() if r.strip()]
                    cols_sql = ",".join(col_names)
                    for i in range(0, len(rows), 200):
                        chunk = ",".join(rows[i:i + 200])
                        parts.append(f"INSERT INTO `{tbl}` ({cols_sql}) VALUES {chunk};")

        for vw in views:
            ct = run_q(f"SHOW CREATE VIEW `{db}`.`{vw}`;")
            view_stmt = ct.split("\t")[1].strip()
            view_stmt = re.sub(r"\s+DEFINER=`[^`]+`@`[^`]+`", "", view_stmt, flags=re.I)
            view_stmt = re.sub(r"\s+SQL\s+SECURITY\s+DEFINER", "", view_stmt, flags=re.I)
            parts.append(f"DROP VIEW IF EXISTS `{vw}`;")
            parts.append(view_stmt + ";")

        procs_raw = run_q(f"SHOW PROCEDURE STATUS WHERE Db='{db}';").splitlines()
        for pline in procs_raw:
            if not pline.strip():
                continue
            pname = pline.split("\t")[1]
            cp = run_q(f"SHOW CREATE PROCEDURE `{db}`.`{pname}`;")
            mid = cp.split("\t", 2)[2].rsplit("\t", 3)[0].strip()
            mid = re.sub(r"^CREATE\s+DEFINER=`[^`]+`@`[^`]+`\s+PROCEDURE", "CREATE PROCEDURE", mid, flags=re.I)
            parts.append(f"DROP PROCEDURE IF EXISTS `{pname}`;")
            parts.append("DELIMITER ;;")
            parts.append(mid + " ;;")
            parts.append("DELIMITER ;")

    parts.append("SET FOREIGN_KEY_CHECKS=1;")
    with open(out_sql_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(parts) + "\n")


def pack_bundle(ttyx_dir, out_tar_gz):
    ttyx = Path(ttyx_dir)
    include_items = [
        "Server",
        "wwwroot",
        "lol_sepay_server.py",
        "lol_gm_module.py",
        "LOL_SePay_Code.gs",
        "lol_sepay_config.json",
        "lol_sepay_history.json",
    ]
    with tempfile.TemporaryDirectory() as td:
        dump_path = Path(td) / "lol_db_seed.sql"
        mysqldump = ttyx / "mysql" / "bin" / "mysqldump.exe"
        mysql_exe = ttyx / "mysql" / "bin" / "mysql.exe"
        if mysqldump.exists():
            subprocess.run(
                [str(mysqldump), "-h127.0.0.1", "-P3306", "-uroot", "-p123456", "--routines", "--triggers", "--databases", *GAME_DBS, f"--result-file={dump_path}"],
                check=True,
            )
        elif mysql_exe.exists():
            dump_via_mysql_cli(mysql_exe, dump_path)

        def filter_fn(ti):
            low = ti.name.lower()
            if low.endswith(".log") or "/log/" in low or "__pycache__" in low or low.endswith(".apk") or ".bak" in low:
                return None
            return ti

        with tarfile.open(out_tar_gz, "w:gz") as tf:
            for item in include_items:
                p = ttyx / item
                if p.exists():
                    tf.add(str(p), arcname=item, filter=filter_fn)
            for dll_name in ("msvcr100.dll", "msvcp100.dll", "odbc32.dll", "odbcint.dll"):
                dll_path = Path(r"C:\Windows\SysWOW64") / dll_name
                if dll_path.exists():
                    tf.add(str(dll_path), arcname=f"Server/bin/{dll_name}")
            for dll_name in ("myodbc5.dll", "myodbc5S.dll"):
                dll_path = Path(r"C:\Program Files (x86)\MySQL\Connector ODBC 5.1") / dll_name
                if dll_path.exists():
                    tf.add(str(dll_path), arcname=f"Server/bin/{dll_name}")
            if dump_path.exists():
                tf.add(str(dump_path), arcname="lol_db_seed.sql")
    print(f"[PACK] Created {out_tar_gz} ({os.path.getsize(out_tar_gz)} bytes)")


def download_bundle(target_dir):
    with tempfile.TemporaryDirectory() as td:
        tar_path = os.path.join(td, BUNDLE_REMOTE)
        download_hf_file(BUNDLE_REMOTE, tar_path)
        os.makedirs(target_dir, exist_ok=True)
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(target_dir)
    print(f"[BUNDLE] Extracted to {target_dir}")


def dump_and_backup():
    repo, token = get_hf_config()
    if not repo or not token:
        print("[BACKUP] Bỏ qua vì chưa cấu hình HF_REPO / HF_TOKEN")
        return
    with tempfile.TemporaryDirectory() as td:
        sql_path = Path(td) / "lol_db_backup.sql"
        gz_path = Path(td) / DB_BACKUP_REMOTE
        subprocess.run(
            ["mysqldump", "-h127.0.0.1", "-P3306", "-uroot", "-p123456", "--routines", "--triggers", "--databases", *GAME_DBS, f"--result-file={sql_path}"],
            check=True,
        )
        with open(sql_path, "rb") as src, gzip.open(gz_path, "wb") as dst:
            shutil.copyfileobj(src, dst)
        upload_hf_lfs(gz_path, DB_BACKUP_REMOTE, commit_message=f"Auto backup {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}")


def restore_db():
    repo, token = get_hf_config()
    if not repo or not token:
        return
    with tempfile.TemporaryDirectory() as td:
        gz_path = Path(td) / DB_BACKUP_REMOTE
        sql_path = Path(td) / "restore.sql"
        try:
            download_hf_file(DB_BACKUP_REMOTE, gz_path)
        except Exception as e:
            print(f"[RESTORE] Chưa có backup mới trên HF ({e}), giữ DB hiện tại.")
            return
        with gzip.open(gz_path, "rb") as src, open(sql_path, "wb") as dst:
            shutil.copyfileobj(src, dst)
        with open(sql_path, "rb") as fin:
            subprocess.run(["mysql", "-h127.0.0.1", "-P3306", "-uroot", "-p123456"], stdin=fin, check=True)
        print("[RESTORE] Khôi phục DB từ HF Dataset thành công!")


def daemon(interval_sec=600):
    while True:
        time.sleep(interval_sec)
        try:
            dump_and_backup()
        except Exception as e:
            print(f"[BACKUP ERR] {e}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "pack-bundle":
        pack_bundle(sys.argv[2], sys.argv[3])
    elif cmd == "upload-file":
        upload_hf_lfs(sys.argv[2], sys.argv[3])
    elif cmd == "download-bundle":
        download_bundle(sys.argv[2])
    elif cmd == "dump-and-backup":
        dump_and_backup()
    elif cmd == "restore-db":
        restore_db()
    elif cmd == "daemon":
        daemon(int(sys.argv[2]) if len(sys.argv) > 2 else 600)
    else:
        print(__doc__)
