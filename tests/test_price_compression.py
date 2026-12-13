"""Lossless price encoding: preserve ordinary Parquet consumers and atomic writes."""
import pandas as pd
import pytest
from radar import store


def fixture():
    return pd.DataFrame({"ticker":["SPY","AAA","SPY","AAA"],
        "date":["2026-12-09","2026-12-09","2026-12-10","2026-12-10"],
        "close":[100.125,7.25,100.5,float("nan")],
        "volume":[1000,0,500,700]})


def test_prices_lossless_zstd_and_legacy_reader(tmp_path,monkeypatch):
    pa=pytest.importorskip("pyarrow")
    pq=pytest.importorskip("pyarrow.parquet")
    monkeypatch.setattr(store,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(store,"FORMAT","parquet")
    df=fixture()
    store.write("prices",df)
    target=tmp_path/"prices.parquet"
    pd.testing.assert_frame_equal(pd.read_parquet(target),df)
    pd.testing.assert_frame_equal(store.read("prices"),df)
    expected="ZSTD" if pa.Codec.is_available("zstd") else "SNAPPY"
    metadata=pq.ParquetFile(target).metadata
    assert {metadata.row_group(i).column(j).compression for i in range(metadata.num_row_groups) for j in range(metadata.num_columns)}=={expected}
    assert sorted(x.name for x in tmp_path.iterdir())==["prices.parquet"]


def test_price_failed_write_keeps_previous_bytes(tmp_path,monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setattr(store,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(store,"FORMAT","parquet")
    df=fixture();store.write("prices",df)
    path=tmp_path/"prices.parquet";before=path.read_bytes()
    def fail(self,path,**kwargs):
        path.write_bytes(b"partial output")
        raise OSError("simulated disk failure")
    monkeypatch.setattr(pd.DataFrame,"to_parquet",fail)
    with pytest.raises(OSError):store.write("prices",df)
    assert path.read_bytes()==before
    assert sorted(x.name for x in tmp_path.iterdir())==["prices.parquet"]


def test_exact_noop_price_upsert_skips_write_but_changed_price_does_not(tmp_path,monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setattr(store,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(store,"FORMAT","parquet")
    df=fixture();store.write("prices",df)
    target=tmp_path/"prices.parquet";before=target.read_bytes()
    original=store.write;calls=[]
    def record(name,value):
        calls.append(name);return original(name,value)
    monkeypatch.setattr(store,"write",record)
    # keep=first preserves existing row order and values.
    store.upsert("prices",df.iloc[[0]],["date","ticker"],keep="first")
    assert not calls
    assert target.read_bytes()==before
    change=df.iloc[[0]].copy();change["close"]=101.0
    store.upsert("prices",change,["date","ticker"],keep="last")
    assert calls==["prices"]
    assert store.read("prices").query("ticker=='SPY' and date=='2026-12-09'").iloc[0]["close"]==101.0

def test_legacy_codec_rewritten_not_skipped(tmp_path,monkeypatch):
    pa=pytest.importorskip("pyarrow")
    if not pa.Codec.is_available("zstd"):pytest.skip("zstd unavailable")
    monkeypatch.setattr(store,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(store,"FORMAT","parquet")
    df=fixture();df.to_parquet(tmp_path/"prices.parquet",compression="snappy",index=False)
    assert not store.unchanged_price_snapshot(store.read("prices"),df)
    store.upsert("prices",df.iloc[[0]],["date","ticker"],keep="first")
    assert store.unchanged_price_snapshot(store.read("prices"),df)


@pytest.mark.parametrize("name",["events","event_returns","trade_returns","quality_issues","evidence_history"])
def test_large_tables_lossless_and_exact_noop(tmp_path,monkeypatch,name):
    pa=pytest.importorskip("pyarrow")
    pq=pytest.importorskip("pyarrow.parquet")
    monkeypatch.setattr(store,"store_dir",lambda:tmp_path)
    monkeypatch.setattr(store,"FORMAT","parquet")
    df=fixture()
    store.write(name,df)
    target=tmp_path/(name+".parquet")
    pd.testing.assert_frame_equal(pd.read_parquet(target),df)
    meta=pq.ParquetFile(target).metadata
    codec="ZSTD" if pa.Codec.is_available("zstd") else "SNAPPY"
    assert all(meta.row_group(i).column(j).compression==codec for i in range(meta.num_row_groups) for j in range(meta.num_columns))
    before=target.read_bytes()
    calls=[]
    original=store.write
    def track(n,frame):
        calls.append(n);return original(n,frame)
    monkeypatch.setattr(store,"write",track)
    store.upsert(name,df.iloc[[0]],["date","ticker"],keep="first")
    assert calls==[]
    assert target.read_bytes()==before
    change=df.iloc[[0]].copy();change["close"]=102.
    store.upsert(name,change,["date","ticker"])
    assert calls==[name]
    assert store.read(name).query("ticker=='SPY' and date=='2026-12-09'").iloc[0]["close"]==102.
