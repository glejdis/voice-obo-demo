"""One-shot job: uploads docs-sample/<container>/* into Blob storage.

Runs inside the VNet (storage is reachable only through its private endpoint) using the container app
identity, which holds a *temporary* Blob Data Contributor role only while this job runs.
"""
import os
import pathlib
import sys
import time

from azure.core.exceptions import HttpResponseError
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient


def main() -> int:
    account = os.environ["STORAGE_ACCOUNT"]
    credential = ManagedIdentityCredential(client_id=os.environ.get("MANAGED_IDENTITY_CLIENT_ID") or None)
    service = BlobServiceClient(f"https://{account}.blob.core.windows.net", credential=credential)
    root = pathlib.Path(__file__).parent / "docs-sample"

    uploaded = 0
    for container_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        client = service.get_container_client(container_dir.name)
        for file in sorted(container_dir.iterdir()):
            for attempt in range(1, 31):  # a fresh role assignment can take a few minutes to propagate
                try:
                    client.upload_blob(file.name, file.read_bytes(), overwrite=True)
                    break
                except HttpResponseError as error:
                    if error.status_code != 403 or attempt == 30:
                        raise
                    print(f"403 while uploading {container_dir.name}/{file.name}; waiting for role propagation ({attempt}/30)", flush=True)
                    time.sleep(10)
            print(f"uploaded {container_dir.name}/{file.name}", flush=True)
            uploaded += 1
    print(f"done: {uploaded} documents", flush=True)
    return 0 if uploaded else 1


if __name__ == "__main__":
    sys.exit(main())
