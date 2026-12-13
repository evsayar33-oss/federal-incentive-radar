"""Tablo deposu. pyarrow varsa Parquet, yoksa sıkıştırılmış CSV kullanır.

Tüm tablolar `store/` içinde düz dosyalardır. GitHub Actions bu klasörü 'data' dalına commit eder.
Streamlit uygulaması aynı dosyaları raw.githubusercontent.com üzerinden okur.
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import numpy as np

from .settings import store_dir

try:
    import pyarrow  # noqa: F401
    FORMAT = "parquet"
except ImportError:  # yerel test ortamı
    FORMAT = "csv"

EXT = {"parquet": ".parquet", "csv": ".csv.gz"}
COMPRESSED_TABLES = frozenset({"prices","events","event_returns","trade_returns","quality_issues","evidence_history"})


def _path(name: str, fmt: str | None = None) -> Path:
    return store_dir() / f"{name}{EXT[fmt or FORMAT]}"


def exists(name: str) -> bool:
    return any(_path(name, f).exists() for f in EXT)


def read(name: str) -> pd.DataFrame:
    for fmt in (FORMAT, "parquet", "csv"):
        p = _path(name, fmt)
        if p.exists():
            if fmt == "parquet":
                try:
                    return pd.read_parquet(p)
                except ImportError:
                    continue
            return pd.read_csv(p, low_memory=False)
    return pd.DataFrame()


def write(name: str, df: pd.DataFrame) -> None:
    df = df.reset_index(drop=True)
    p = _path(name)
    if FORMAT == "parquet":
        # Karışık tipli object sütunlarını metne çevir (Parquet şema hatasını önler).
        for c in df.columns:
            if df[c].dtype == object:
                df[c] = df[c].map(lambda v: v if v is None or isinstance(v, str) else str(v))
        if name in COMPRESSED_TABLES:
            # Keep the existing Parquet schema and path. Only the lossless
            # transport encoding changes; a failed write preserves the last file.
            codec = pyarrow.Codec.is_available("zstd")
            with tempfile.NamedTemporaryFile(dir=p.parent, prefix=f".{p.name}.", delete=False) as stream:
                temporary = Path(stream.name)
            try:
                options = {"compression": "zstd", "compression_level": 3} if codec else {"compression": "snappy"}
                df.to_parquet(temporary, engine="pyarrow", index=False, **options)
                stored=temporary.stat().st_size
                temporary.replace(p)
                print(f"PARQUET_STORAGE {name} rows={len(df)} stored_bytes={stored} codec={options['compression']}")
            finally:
                temporary.unlink(missing_ok=True)
        else:
            df.to_parquet(p, index=False)
    else:
        df.to_csv(p, index=False, compression="gzip")


def unchanged_parquet_snapshot(name,old,merged):
    """Skip only a byte-value-equivalent no-op on the current price codec.

    No price corrections or rows are omitted. Unsupported dtypes, legacy
    encodings and uncertain comparisons use the existing atomic writer.
    """
    if FORMAT!="parquet" or name not in COMPRESSED_TABLES or not _path(name).is_file() or old.empty:
        return False
    try:
        candidate=merged.reset_index(drop=True)
        if not old.equals(candidate):
            return False
        for c in old.columns:
            left,right=old[c],candidate[c]
            if isinstance(left.dtype,np.dtype) and left.dtype.kind in "biuf":
                a,b=left.to_numpy(),right.to_numpy()
                # Signed zero and all float bit patterns must also agree.
                bits=np.dtype(f"u{a.dtype.itemsize}")
                if not np.array_equal(a.view(bits),b.view(bits)):
                    return False
            elif left.dtype==object:
                if any(type(x) not in (str,type(None)) or type(x)!=type(y) or x!=y
                       for x,y in zip(left,right)):
                    return False
            elif isinstance(left.dtype,pd.StringDtype):
                # Same dtype and pandas value equality already verified.
                pass
            else:
                return False
        from pyarrow import parquet
        meta=parquet.ParquetFile(_path(name)).metadata
        codec="ZSTD" if pyarrow.Codec.is_available("zstd") else "SNAPPY"
        return meta.num_row_groups>0 and all(meta.row_group(i).column(j).compression==codec
                    for i in range(meta.num_row_groups) for j in range(meta.num_columns))
    except (OSError,ValueError,TypeError,ImportError,AttributeError):
        return False


def unchanged_price_snapshot(old,merged):
    return unchanged_parquet_snapshot("prices",old,merged)


def upsert(name: str, new: pd.DataFrame, key: list[str] | str, keep: str = "last") -> pd.DataFrame:
    if new is None or new.empty:
        return read(name)
    old = read(name)
    merged = new if old.empty else pd.concat([old, new], ignore_index=True)
    key = [key] if isinstance(key, str) else key
    for k in key:
        merged[k] = merged[k].astype(str)
    merged = merged.drop_duplicates(subset=key, keep=keep)
    if not unchanged_parquet_snapshot(name,old,merged):
        write(name, merged)
    return merged


def append(name: str, new: pd.DataFrame) -> pd.DataFrame:
    if new is None or new.empty:
        return read(name)
    old = read(name)
    merged = new if old.empty else pd.concat([old, new], ignore_index=True)
    write(name, merged)
    return merged


# ---- JSON durum dosyaları -------------------------------------------------

def load_json(name: str, default=None):
    p = store_dir() / f"{name}.json"
    if not p.exists():
        return {} if default is None else default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_json(name: str, obj) -> None:
    p = store_dir() / f"{name}.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent,
                                     prefix=f".{p.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(obj, stream, ensure_ascii=False, indent=2, default=str)
            stream.close()
            temporary.replace(p)
        finally:
            temporary.unlink(missing_ok=True)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
