"""Sandbox entrypoint: copy PREDICTED.json to /output (offline, no secrets)."""
import shutil
from pathlib import Path
def main():
    src = Path(__file__).with_name("PREDICTED.json")
    out = Path("/output"); out.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, out / "PREDICTED.json")
    print("wrote", out / "PREDICTED.json")
if __name__ == "__main__":
    main()
