import json
import pytest
import launch

DRAINER = "DrA1nerXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
PUMP_FLOW = ["ComputeBudget111111111111111111111111111111",
             "11111111111111111111111111111111",
             "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
             "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"]

TWEET ={"text": "the government just banned dogs from riding scooters lmao",
         "author": "elonmusk", "url": "https://x.com/elonmusk/status/1"}


def test_tx_normal_do_pumpfun_passa():
    launch.check_programs(PUMP_FLOW, uses_lut=False)


def test_programa_desconhecido_e_recusado():
    with pytest.raises(SystemExit, match=DRAINER):
        launch.check_programs(PUMP_FLOW + [DRAINER], uses_lut=False)


def test_lookup_table_e_recusada_mesmo_com_programas_conhecidos():
    with pytest.raises(SystemExit, match="lookup table"):
        launch.check_programs(PUMP_FLOW, uses_lut=True)


def _rpc_stub(before, after, err=None):
    def post(url, **kw):
        m = kw["json"]["method"]
        body = {"value": before} if m == "getBalance" else {
            "value": {"err": err, "accounts": [{"lamports": after}]}}
        return type("R", (), {"json": lambda self: {"result": body}})()
    return post


def test_custo_dentro_do_teto_passa(monkeypatch):
    # 1 SOL de compra + 0.02 de rent/taxa, teto 1.05
    monkeypatch.setattr(launch.requests, "post", _rpc_stub(3_000_000_000, 1_980_000_000))
    assert launch.check_cost(b"tx", "MinhaCarteira", int(1.05e9)) == 1_020_000_000


def test_tx_que_drena_a_carteira_e_recusada(monkeypatch):
    # programas podiam ser todos legitimos; o que denuncia e o saldo indo a zero
    monkeypatch.setattr(launch.requests, "post", _rpc_stub(3_000_000_000, 0))
    with pytest.raises(SystemExit, match="RECUSADO"):
        launch.check_cost(b"tx", "MinhaCarteira", int(1.05e9))


def test_simulacao_com_erro_nao_envia(monkeypatch):
    monkeypatch.setattr(launch.requests, "post",
                        _rpc_stub(3_000_000_000, 2_000_000_000, err={"InstructionError": [0, "X"]}))
    with pytest.raises(SystemExit, match="simulacao falhou"):
        launch.check_cost(b"tx", "MinhaCarteira", int(1.05e9))


def test_variante_que_se_diz_oficial_e_barrada():
    assert launch._impersonates({"name": "Official Elon Coin", "symbol": "ELON"}, "elonmusk")
    assert launch._impersonates({"name": "ElonMusk Token", "symbol": "EM"}, "elonmusk")


def test_variante_que_so_referencia_a_narrativa_passa():
    assert not launch._impersonates({"name": "Scooter Dog", "symbol": "SCOOT"}, "elonmusk")


def test_variants_filtra_impersonation(monkeypatch):
    class R:
        def json(self):
            return {"response": json.dumps([
                {"name": "Official Elonmusk Coin", "symbol": "OEC", "description": "a"},
                {"name": "Scooter Dog", "symbol": "SCOOT", "description": "b"}])}
    monkeypatch.setattr(launch.requests, "post", lambda *a, **k: R())
    assert [v["symbol"] for v in launch.variants(TWEET)] == ["SCOOT"]


def test_watch_nao_repete_tweet_ja_visto(tmp_path, monkeypatch):
    page = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": {"timeline": {"entries": [
            {"content": {"tweet": {"id_str": "42", "full_text": "gm"}}}]}}}}) + "</script>"
    monkeypatch.setattr(launch.requests, "get",
                        lambda *a, **k: type("R", (), {"text": page, "status_code": 200})())
    seen = tmp_path / "seen.json"
    assert len(launch.watch_accounts(["jack"], str(seen))) == 1
    assert launch.watch_accounts(["jack"], str(seen)) == []  # 2a rodada: nada novo


def test_fallback_sempre_da_ticker_valido():
    for v in launch._fallback(TWEET["text"]):
        assert 1 <= len(v["symbol"]) <= 5 and v["symbol"].isupper()
        assert v["name"] and len(v["description"]) <= 180


def test_fallback_com_texto_sem_letras():
    assert launch._fallback("123 !!! 456")[0]["symbol"] == "MEME"


def test_variants_cai_no_fallback_quando_ollama_morre(monkeypatch):
    monkeypatch.setattr(launch.requests, "post", lambda *a, **k: 1 / 0)
    vs = launch.variants(TWEET, n=3)
    assert 1 <= len(vs) <= 3 and all(v["symbol"] for v in vs)


def test_variants_desembrulha_json_do_modelo(monkeypatch):
    class R:
        def json(self):
            return {"response": '{"coins":[{"name":"Scooter Dog","symbol":"scoot!","description":"x"}]}'}
    monkeypatch.setattr(launch.requests, "post", lambda *a, **k: R())
    assert launch.variants(TWEET) == [
        {"name": "Scooter Dog", "symbol": "SCOOT", "description": "x"}]
