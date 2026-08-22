"""Launcher de meme coin: tweet -> variantes -> create + dev-buy 1 SOL na mesma tx.

Uso:
    python launch.py --watch elonmusk,vitalikbuterin          # so captura sinal, nao lanca
    python launch.py https://x.com/user/status/123            # dry-run: mostra variantes
    python launch.py <url> --pick 2 --sol 1 --icon logo.png --go       # cria uma variante
    python launch.py <url> --all --sol 1 --icon logo.png --go          # cria TODAS variantes (funnel)
    python launch.py <url> --pick 2 --sol 0.01 --icon logo.png --go    # teste real barato (~0.02 SOL)
    python launch.py <url> --pick 2 --sol 1 --icon logo.png --dry-tx   # tudo ate simulacao, nao envia
    python launch.py --loop elonmusk,vitalikbuterin --sol 1 --icon logo.png  # loop auto (funnel)

Requer no .env: PRIVKEY (base58 da carteira), RPC (opcional).

O campo twitter do metadata e preenchido automaticamente com a URL do tweet de origem
(attribuicao de autoria: "esta moeda e sobre este tweet"). Nao ha opcao --twitter:
o comprador ve o tweet fonte, nao uma conta de projeto fabricada.

CARTEIRA: use uma carteira separada, com o SOL de UMA operacao. Nunca a principal.
A tx e montada por um servico de terceiro (pumpportal) - este script inspeciona os
bytes antes de assinar (allowlist de programas + teto de gasto por simulacao), mas
segregar a carteira e a unica protecao que nao depende do codigo estar certo.
"""
import base64
import io
import json
import os
import re
import sys
import time
import requests
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
RPC = os.getenv("RPC", "https://api.mainnet-beta.solana.com")
OLLAMA = os.getenv("OLLAMA", "http://localhost:11434")

# A tx vem montada pelo pumpportal. Nada dela e confiavel: se o endpoint for
# comprometido ou a resposta interceptada, o que volta pode ser uma tx que drena
# a carteira. Por isso nada e assinado antes de passar por check_programs (o que
# a tx PODE chamar) e check_cost (quanto ela PODE gastar, medido por simulacao).
ALLOWED_PROGRAMS = {
    "11111111111111111111111111111111",              # System
    "ComputeBudget111111111111111111111111111111",   # Compute Budget
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",   # SPL Token
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",  # Associated Token Account
    "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s",   # Metaplex Token Metadata
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",   # pump.fun
}
COST_BUFFER_SOL = 0.05  # rent do mint + ATA + taxa de prioridade; sobra e recusada


def scrape_tweet(url):
    """Texto + autor do tweet, sem API key (fxtwitter espelha o embed publico)."""
    tid = re.search(r"/status/(\d+)", url)
    if not tid:
        raise SystemExit("URL nao parece um tweet: " + url)
    r = requests.get(f"https://api.fxtwitter.com/status/{tid.group(1)}", timeout=15)
    r.raise_for_status()
    t = r.json()["tweet"]
    return {"text": t["text"], "author": t["author"]["screen_name"], "url": t["url"]}


def watch_accounts(handles, seen_path=None, interval=900, max_retries=3, base_delay=2.0):
    """Tweets novos das contas indicadas, sem API key. Guarda os ids ja vistos para
    nao repetir. Captura sinal e para ai: nao gera moeda, nao lanca, nao decide nada.
    
    Gratuito: usa syndication.twitter.com com backoff exponencial no 429.
    interval: segundos entre polls (default 900 = 15 min). Para 5-10 contas.
    """
    import time
    
    seen_path = seen_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
    seen = set(json.load(open(seen_path))) if os.path.exists(seen_path) else set()
    fresh = []
    
    for i, h in enumerate(handles):
        h = h.strip().lstrip("@")
        if not h:
            continue
            
        # delay entre handles para nao estourar rate limit
        if i > 0:
            time.sleep(2)
        
        for attempt in range(max_retries):
            try:
                r = requests.get(
                    f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{h}",
                    timeout=20, headers={"User-Agent": "Mozilla/5.0"})
                
                if r.status_code == 429:
                    wait = base_delay * (2 ** attempt)  # 2s, 4s, 8s...
                    print(f"  [RATE LIMIT] @{h} 429 - aguardando {wait}s (tentativa {attempt+1}/{max_retries})",
                          file=sys.stderr)
                    time.sleep(wait)
                    continue
                    
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                    
                blob = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
                if not blob:
                    raise RuntimeError("HTML inesperado (sem __NEXT_DATA__)")
                entries = json.loads(blob.group(1))["props"]["pageProps"]["timeline"]["entries"]
                
                # sucesso - processa entries
                for e in entries:
                    t = (e.get("content") or {}).get("tweet") or {}
                    tid = t.get("id_str")
                    if tid and tid not in seen:
                        seen.add(tid)
                        fresh.append({"text": t.get("full_text") or t.get("text", ""), "author": h,
                                      "url": f"https://x.com/{h}/status/{tid}"})
                break  # sai do loop de retry
                
            except Exception as e:
                if attempt == max_retries - 1:
                    print(f"! nao consegui ler @{h} apos {max_retries} tentativas ({e}); "
                          f"passe a URL do tweet direto", file=sys.stderr)
                else:
                    wait = base_delay * (2 ** attempt)
                    time.sleep(wait)
    
    json.dump(sorted(seen), open(seen_path, "w"))
    return fresh


def _impersonates(v, author):
    """True se o nome/simbolo se apresenta como a moeda oficial de alguem. Referenciar
    uma narrativa publica e legitimo; dizer que voce e o dono dela nao e."""
    blob = f'{v["name"]} {v["symbol"]}'.lower()
    return (author.lower() in blob.replace(" ", "")
            or any(w in blob for w in ("official", "oficial", "verified", "dao by", "by @")))


def _fallback(text):
    words = [w for w in re.findall(r"[A-Za-z]{3,}", text)][:6] or ["MEME"]
    out = []
    for w in words[:5]:
        out.append({"name": w.capitalize(), "symbol": w[:5].upper(),
                    "description": text[:180]})
    return out


def generate_icon(text, symbol, out_path):
    """Gera PNG 200x200 com texto do tweet + simbolo. Simples, deterministico, gratis."""
    img = Image.new("RGBA", (200, 200), (15, 20, 30, 255))
    draw = ImageDraw.Draw(img)
    
    # fundo gradiente simples
    for y in range(200):
        alpha = int(255 * (1 - y / 200) * 0.3)
        draw.line([(0, y), (200, y)], fill=(30, 60, 120, alpha))
    
    # extrai palavras-chave do tweet para o icon
    words = [w for w in re.findall(r"[A-Za-z]{4,}", text.upper())][:3]
    if not words:
        words = [symbol]
    
    # desenha simbolo grande no centro
    try:
        font_large = ImageFont.truetype("arial.ttf", 60)
        font_small = ImageFont.truetype("arial.ttf", 18)
    except:
        font_large = ImageFont.load_default()
        font_small = ImageFont.load_default()
    
    # simbolo principal
    bbox = draw.textbbox((0, 0), symbol, font=font_large)
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((200 - w) // 2, 50), symbol, font=font_large, fill=(255, 220, 50, 255))
    
    # palavras-chave do tweet em volta
    y_pos = 130
    for word in words[:3]:
        bbox = draw.textbbox((0, 0), word, font=font_small)
        w = bbox[2] - bbox[0]
        draw.text(((200 - w) // 2, y_pos), word, font=font_small, fill=(180, 200, 255, 200))
        y_pos += 22
    
    # borda
    draw.rectangle([(0, 0), (199, 199)], outline=(80, 120, 200, 150), width=2)
    
    img.save(out_path, "PNG")
    return out_path


def check_programs(program_ids, uses_lut):
    """Recusa a tx se ela chamar qualquer programa fora da lista do fluxo pump.fun."""
    if uses_lut:
        raise SystemExit("RECUSADO: tx usa address lookup table - os programas chamados "
                         "nao sao todos visiveis nos bytes. O create do pump.fun nao precisa disso.")
    unknown = sorted(set(program_ids) - ALLOWED_PROGRAMS)
    if unknown:
        raise SystemExit("RECUSADO: tx chama programa fora da allowlist: " + ", ".join(unknown))


def variants(tweet, n=5):
    """Pede n nomes/tickers ao qwen2.5:7b local; heuristica se o Ollama estiver fora."""
    prompt = (
        f'Tweet de @{tweet["author"]}: "{tweet["text"]}"\n\n'
        f"Gere {n} ideias de meme coin baseadas nesse tweet. Responda SO um array JSON "
        'de objetos {"name","symbol","description"}. symbol = 3-8 letras maiusculas, '
        "name <= 32 chars, description <= 180 chars."
    )
    try:
        r = requests.post(f"{OLLAMA}/api/generate", timeout=120, json={
            "model": "qwen2.5:7b", "prompt": prompt, "stream": False, "format": "json"})
        raw = r.json()["response"]
        data = json.loads(raw)
        if isinstance(data, dict):  # modelo as vezes embrulha em {"coins": [...]}
            data = next(v for v in data.values() if isinstance(v, list))
        out = [{"name": d["name"][:32], "symbol": re.sub(r"[^A-Z]", "", d["symbol"].upper())[:8],
                "description": d.get("description", tweet["text"])[:180]} for d in data]
        out = [d for d in out if d["symbol"] and not _impersonates(d, tweet["author"])]
        return out[:n] or _fallback(tweet["text"])
    except Exception as e:
        print(f"! ollama indisponivel ({e}); usando heuristica", file=sys.stderr)
        return [d for d in _fallback(tweet["text"]) if not _impersonates(d, tweet["author"])][:n]


def check_cost(signed, signer_pubkey, max_lamports):
    """Simula a tx e recusa se o saldo cair mais do que o teto. Pega o caso em que
    os programas sao legitimos mas os valores/contas nao (ex.: transfer do saldo todo)."""
    rpc = lambda m, p: requests.post(RPC, timeout=60, json={
        "jsonrpc": "2.0", "id": 1, "method": m, "params": p}).json()
    before = rpc("getBalance", [signer_pubkey])["result"]["value"]
    sim = rpc("simulateTransaction", [base64.b64encode(bytes(signed)).decode(), {
        "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True,
        "accounts": {"encoding": "base64", "addresses": [signer_pubkey]}}])["result"]["value"]
    if sim["err"]:
        raise SystemExit(f"simulacao falhou ({sim['err']}): {(sim.get('logs') or [])[-3:]}")
    spent = before - sim["accounts"][0]["lamports"]
    if spent > max_lamports:
        raise SystemExit(f"RECUSADO: a tx gastaria {spent / 1e9:.4f} SOL, teto e "
                         f"{max_lamports / 1e9:.4f} SOL. Nao foi enviada.")
    return spent


def launch(pick, sol, icon, tweet, priority_fee=0.001, slippage=5, dry_tx=False):
    """Sobe metadata no IPFS e manda UMA tx que cria o mint e compra `sol` SOL.
    Se dry_tx=True: percorre todo caminho (upload, montagem, inspecao, simulacao) e para antes do send.
    """
    import base58
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction

    signer = Keypair.from_base58_string(os.environ["PRIVKEY"])
    mint = Keypair()

    # description = sua fala sobre a narrativa (pode citar o tweet).
    # twitter = atribuicao de autoria: o URL do tweet de origem.
    # Isso diz "esta moeda e sobre este tweet", nao "esta moeda e do autor do tweet".
    fields = {"name": pick["name"], "symbol": pick["symbol"],
              "description": pick["description"], "showName": "true",
              "twitter": tweet["url"]}
    meta = requests.post("https://pump.fun/api/ipfs", timeout=60, data=fields,
        files={"file": (os.path.basename(icon), open(icon, "rb"), "image/png")})
    meta.raise_for_status()
    uri = meta.json()["metadataUri"]
    print(f"  metadata upado: {uri}")

    # verifica metadata no IPFS (fetch de volta)
    try:
        verify = requests.get(uri, timeout=30)
        verify.raise_for_status()
        v = verify.json()
        if v.get("name") != pick["name"]:
            raise SystemExit(f"METADATA MISMATCH: name={v.get('name')} != {pick['name']}")
        if v.get("symbol") != pick["symbol"]:
            raise SystemExit(f"METADATA MISMATCH: symbol={v.get('symbol')} != {pick['symbol']}")
        if v.get("description") != pick["description"]:
            raise SystemExit(f"METADATA MISMATCH: description diferente")
        if v.get("twitter") != tweet["url"]:
            raise SystemExit(f"METADATA MISMATCH: twitter={v.get('twitter')} != {tweet['url']}")
        print(f"  [VERIFY] Metadata confere: name, symbol, description, twitter OK")
    except Exception as e:
        raise SystemExit(f"Falha ao verificar metadata no IPFS: {e}")

    tx = requests.post("https://pumpportal.fun/api/trade-local", timeout=60, json={
        "publicKey": str(signer.pubkey()), "action": "create",
        "tokenMetadata": {"name": pick["name"], "symbol": pick["symbol"], "uri": uri},
        "mint": str(mint.pubkey()), "denominatedInSol": "true", "amount": sol,
        "slippage": slippage, "priorityFee": priority_fee, "pool": "pump"})
    if tx.status_code != 200:
        raise SystemExit(f"pumpportal recusou: {tx.status_code} {tx.text}")

    # --- inspecao antes de assinar: os bytes vieram de terceiro ---
    msg = VersionedTransaction.from_bytes(tx.content).message
    keys = [str(k) for k in msg.account_keys]
    prog_ids = [keys[i.program_id_index] for i in msg.instructions]
    
    # imprime program IDs da tx real para confronto com allowlist
    print(f"  [TX PROGRAMS] {len(prog_ids)} instrucoes, program IDs:")
    for pid in sorted(set(prog_ids)):
        status = "OK" if pid in ALLOWED_PROGRAMS else "DESCONHECIDO"
        print(f"    {pid}  [{status}]")
    
    check_programs(prog_ids, bool(getattr(msg, "address_table_lookups", None)))
    if keys[0] != str(signer.pubkey()):
        raise SystemExit(f"RECUSADO: fee payer da tx e {keys[0]}, nao a sua carteira.")

    signed = VersionedTransaction(msg, [mint, signer])
    spent = check_cost(signed, str(signer.pubkey()), int((sol + COST_BUFFER_SOL) * 1e9))
    print(f"  checagem ok: {len(msg.instructions)} instrucoes, custo simulado {spent / 1e9:.4f} SOL")

    if dry_tx:
        print(f"  [DRY-TX] Simulacao ok. Nao enviado (--dry-tx).")
        return str(mint.pubkey()), "DRY_TX"

    res = requests.post(RPC, timeout=60, json={
        "jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
        "params": [base58.b58encode(bytes(signed)).decode(),
                   {"encoding": "base58", "skipPreflight": False}]}).json()
    if "error" in res:
        raise SystemExit(f"RPC recusou: {res['error']}")
    return str(mint.pubkey()), res["result"]


def launch_all(variants_list, sol, icon, tweet, priority_fee=0.001, slippage=5, max_parallel=5, dry_tx=False):
    """Lanca TODAS as variantes do mesmo tweet em paralelo (funnel).
    Retorna lista de (symbol, mint, sig, error)."""
    import concurrent.futures
    import threading

    results = []
    lock = threading.Lock()

    def launch_one(v):
        try:
            mint, sig = launch(v, sol, icon, tweet, priority_fee, slippage, dry_tx)
            return (v["symbol"], mint, sig, None)
        except SystemExit as e:
            return (v["symbol"], None, None, str(e))
        except Exception as e:
            return (v["symbol"], None, None, f"{type(e).__name__}: {e}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_parallel) as ex:
        futures = [ex.submit(launch_one, v) for v in variants_list]
        for f in concurrent.futures.as_completed(futures):
            symbol, mint, sig, err = f.result()
            with lock:
                results.append((symbol, mint, sig, err))
                if err:
                    print(f"  [ERRO] ${symbol}: {err}")
                else:
                    print(f"  [OK]   ${symbol}  mint: {mint}  tx: https://solscan.io/tx/{sig}")
    return results


def main(argv):
    if not argv:
        raise SystemExit(__doc__)
    if argv[0] == "--watch":
        novos = watch_accounts(argv[1].split(","))
        for t in novos:
            print(f'@{t["author"]}: {t["text"][:180]}\n  {t["url"]}\n')
        print(f"{len(novos)} tweets novos. Rode o launch passando a URL de um deles.")
        return
    if argv[0] == "--loop":
        loop_args = argv[1:]
        handles = loop_args[0].split(",") if loop_args else ""
        sol = float(loop_args[loop_args.index("--sol") + 1]) if "--sol" in loop_args else 1.0
        icon = loop_args[loop_args.index("--icon") + 1] if "--icon" in loop_args else os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "icon.png")
        if not os.path.exists(icon):
            raise SystemExit(f"falta a imagem do token: coloque {icon} ou passe --icon caminho.png")
        interval = int(loop_args[loop_args.index("--interval") + 1]) if "--interval" in loop_args else 60
        print(f"[LOOP] Monitorando {len(handles)} contas a cada {interval}s. Ctrl+C para parar.")
        print(f"       Funnel: TODAS as variantes de cada tweet novo. --sol {sol}")
        try:
            while True:
                cycle_start = time.time()
                novos = watch_accounts(handles)
                if novos:
                    print(f"\n[LOOP] {len(novos)} tweets novos detectados:")
                    for t in novos:
                        print(f"  @{t['author']}: {t['text'][:120]}")
                        tweet = scrape_tweet(t["url"])
                        vs = variants(tweet)
                        print(f"    -> {len(vs)} variantes. Lancando funnel...")
                        results = launch_all(vs, sol, icon, tweet)
                        ok = [r for r in results if r[3] is None]
                        err = [r for r in results if r[3] is not None]
                        print(f"    Resumo: {len(ok)} ok, {len(err)} erros")
                        for symbol, mint, sig, _ in ok:
                            print(f"      ${symbol}  mint: {mint}")
                else:
                    print(f"[LOOP] {time.strftime('%H:%M:%S')} - sem tweets novos")
                elapsed = time.time() - cycle_start
                sleep_time = max(0, interval - elapsed)
                if sleep_time > 0:
                    time.sleep(sleep_time)
        except KeyboardInterrupt:
            print("\n[LOOP] Parado pelo usuario.")
        return
    url, args = argv[0], argv[1:]
    sol = float(args[args.index("--sol") + 1]) if "--sol" in args else 1.0
    priority_fee = float(args[args.index("--priority-fee") + 1]) if "--priority-fee" in args else 0.001
    slippage = int(args[args.index("--slippage") + 1]) if "--slippage" in args else 5
    dry_tx = "--dry-tx" in args
    tweet = scrape_tweet(url)
    print(f'@{tweet["author"]}: {tweet["text"][:200]}\n')
    vs = variants(tweet)
    for i, v in enumerate(vs, 1):
        print(f'{i}. ${v["symbol"]:<9} {v["name"]}\n   {v["description"]}')
    if "--go" not in args and not dry_tx:
        print(f"\n(dry-run) escolha com: --pick N --sol {sol} --go")
        print(f"       ou lance todas: --all --sol {sol} --icon logo.png --go")
        print(f"       ou teste sem enviar: --dry-tx --sol {sol} --icon logo.png")
        return
    
    # gera icon automatico se nao passado --icon
    if "--icon" in args:
        icon = args[args.index("--icon") + 1]
    else:
        pick_for_icon = vs[int(args[args.index("--pick") + 1]) - 1 if "--pick" in args else 0]
        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png")
        generate_icon(tweet["text"], pick_for_icon["symbol"], icon)
        print(f"  [ICON] Gerado automaticamente: {icon}")
    
    if not os.path.exists(icon):
        raise SystemExit(f"falta a imagem do token: coloque {icon} ou passe --icon caminho.png")
    launch_kwargs = {"priority_fee": priority_fee, "slippage": slippage, "dry_tx": dry_tx}
    if "--all" in args:
        print(f"\n[FUNNEL] Lancando {len(vs)} variantes do mesmo tweet em paralelo...")
        results = launch_all(vs, sol, icon, tweet, **launch_kwargs)
        ok = [r for r in results if r[3] is None]
        err = [r for r in results if r[3] is not None]
        print(f"\nResumo: {len(ok)} ok, {len(err)} erros")
        for symbol, mint, sig, _ in ok:
            print(f"  ${symbol}  mint: {mint}  tx: https://solscan.io/tx/{sig}")
        for symbol, _, _, e in err:
            print(f"  ${symbol}  ERRO: {e}")
        return
    pick = vs[int(args[args.index("--pick") + 1]) - 1 if "--pick" in args else 0]
    mint, sig = launch(pick, sol, icon, tweet, **launch_kwargs)
    if dry_tx:
        print(f'\n[DRY-TX] Simulacao completa. Mint: {mint} (nao enviado)')
    else:
        print(f'\nlancado ${pick["symbol"]}\n  mint: {mint}\n  tx:   https://solscan.io/tx/{sig}')


if __name__ == "__main__":
    main(sys.argv[1:])