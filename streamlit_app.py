import os
import runpy
from pathlib import Path
from tempfile import gettempdir


os.environ["CHECK_OBAT_DB"] = str(Path(gettempdir()) / "cek-obat-demo.db")
os.environ["CHECK_OBAT_DEMO_JARINGAN"] = "1"
os.environ.pop("FHIR_BASE_URL", None)
os.environ.pop("FHIR_ACCESS_TOKEN", None)

runpy.run_path(str(Path(__file__).with_name("aplikasi_check_obat_final.py")), run_name="__main__")
