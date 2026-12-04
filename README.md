# LOL Truyen Ky Cloud Runtime

Lightweight Docker container runtime for **LOL Truyen Ky** on Render Free (512MB):

- `cloud_proxy.py`: Unified HTTP reverse proxy + RFC 6455 WebSocket (`/ws_game` -> TCP `8902`) + `/health` & `/cloud_diag`.
- `start_cloud.sh`: Downloads server bundle from private Hugging Face dataset, initializes 512MB-tuned MariaDB, runs PHP CLI web server + SePay handler + Wine32 console servers, and starts periodic DB backup.
- `backup_sync.py`: Syncs game bundle & MySQL snapshots with Hugging Face Private Dataset via Git LFS API.
- `mysql_compat.php`: PHP 8.x `mysqli` compatibility layer for legacy `mysql_*` calls.
