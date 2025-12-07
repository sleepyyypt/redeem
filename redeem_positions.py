#!/usr/bin/env python3
"""
Standalone Polymarket redeemer (gasless via relayer).
- Detects redeemable positions for the configured wallet/proxy.
- Optionally submits a batch redeemPositions through the Builder relayer.

Defaults to loading the .env from C:\\Users\\andre\\Desktop\\clob-client-main\\.env
to share credentials with the clob-client setup. Override with --env PATH.
"""

import argparse
import os
import sys
import time
from typing import List, Optional

import requests
from dotenv import load_dotenv

# Relayer + contract constants (Polygon)
RELAYER_URL = "https://relayer-v2.polymarket.com"
CHAIN_ID = 137
CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
USDC_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"

# Default env path requested by user (.env.bot in clob-client-main)
DEFAULT_ENV_PATH = r"C:\Users\andre\Desktop\clob-client-main\.env.bot"

HTTP_SESSION = requests.Session()
HTTP_SESSION.headers.update(
    {
        "User-Agent": "PolymarketRedeemer/1.0",
        "Accept": "application/json",
        "Connection": "keep-alive",
    }
)


def load_env(env_path: Optional[str]) -> None:
    """Load environment variables from a specific .env file first, then fall back to process env."""
    path = env_path or DEFAULT_ENV_PATH
    load_dotenv(path, override=False)
    # Also load from current directory if present (does not override)
    load_dotenv(".env", override=False)


def get_wallet_address(cli_wallet: Optional[str] = None) -> Optional[str]:
    """Pick wallet in priority order: CLI flag, proxy/funder, then common fallbacks."""
    if cli_wallet:
        return cli_wallet
    return (
        os.getenv("POLYMARKET_PROXY_ADDRESS")
        or os.getenv("POLYMARKET_FUNDER_ADDRESS")
        or os.getenv("POLYMARKET_WALLET_ADDRESS")
        or os.getenv("WALLET_ADDRESS")  # fallback names sometimes used in clob-client envs
        or os.getenv("FUNDER_ADDRESS")
        or os.getenv("FUNDING_WALLET")
    )


def fetch_redeemable_positions(wallet: str) -> List[dict]:
    """Fetch positions that are redeemable=true from Polymarket Data API."""
    try:
        url = f"https://data-api.polymarket.com/positions?user={wallet.lower()}&redeemable=true"
        resp = HTTP_SESSION.get(url, timeout=6)
        if resp.status_code != 200:
            print(f"[redeem] Data API error: {resp.status_code}")
            return []
        data = resp.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("positions", []) or []
    except Exception as e:
        print(f"[redeem] Fetch error: {e}")
    return []


def extract_position_value(position: dict) -> float:
    """
    Best-effort extraction of USD value/payout from a position object.
    Tries common fields in order; returns 0.0 if none found/parsable.
    """
    for key in ("value", "payout", "amount", "balance", "usdcValue", "usdValue"):
        if key in position:
            try:
                return float(position[key])
            except Exception:
                pass
    return 0.0


def build_redeem_txns(condition_ids: List[str]):
    """Create SafeTransaction objects for each condition id."""
    from py_builder_relayer_client.models import SafeTransaction, OperationType
    from eth_abi import encode

    txns = []
    fn_selector = bytes.fromhex("01b7037c")  # redeemPositions
    for cond_id in condition_ids:
        cond_bytes = bytes.fromhex(cond_id[2:] if cond_id.startswith("0x") else cond_id)
        calldata = "0x" + fn_selector.hex() + encode(
            ["address", "bytes32", "bytes32", "uint256[]"],
            [USDC_ADDRESS, bytes(32), cond_bytes, [1, 2]],
        ).hex()
        txns.append(
            SafeTransaction(
                to=CTF_ADDRESS,
                operation=OperationType.Call,
                data=calldata,
                value="0",
            )
        )
    return txns


def auto_claim(condition_ids: List[str], dry_run: bool = False) -> bool:
    """Submit batch redeem through relayer. Returns True on success."""
    try:
        from py_builder_relayer_client.client import RelayClient
        from py_builder_signing_sdk.config import BuilderConfig
        from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
        from py_builder_relayer_client.models import RelayerTransactionState
    except ImportError as e:
        print(f"[redeem] Missing package: {e}")
        return False

    api_key = os.getenv("POLYMARKET_API_KEY", "")
    secret = os.getenv("POLYMARKET_API_SECRET") or os.getenv("POLYMARKET_SECRET") or ""
    passphrase = os.getenv("POLYMARKET_PASSPHRASE") or os.getenv("POLYMARKET_API_PASSPHRASE") or ""
    private_key = os.getenv("POLYMARKET_MAGIC_KEY") or os.getenv("POLYMARKET_PRIVATE_KEY") or ""

    if not (api_key and secret and passphrase):
        print("[redeem] Missing API credentials: need POLYMARKET_API_KEY, POLYMARKET_API_SECRET (or POLYMARKET_SECRET), POLYMARKET_PASSPHRASE")
        return False
    if not private_key:
        print("[redeem] Missing POLYMARKET_PRIVATE_KEY (or POLYMARKET_MAGIC_KEY)")
        return False
    if not condition_ids:
        print("[redeem] No condition ids to redeem")
        return True

    builder_creds = BuilderApiKeyCreds(key=api_key, secret=secret, passphrase=passphrase)
    builder_config = BuilderConfig(local_builder_creds=builder_creds)
    client = RelayClient(
        relayer_url=RELAYER_URL,
        chain_id=CHAIN_ID,
        private_key=private_key,
        builder_config=builder_config,
    )

    safe_address = client.get_expected_safe()
    print(f"[redeem] Safe: {safe_address}")
    if not client.get_deployed(safe_address):
        print("[redeem] Safe not deployed, deploying...")
        deploy_resp = client.deploy()
        deploy_res = client.poll_until_state(
            deploy_resp.transaction_id,
            states=[RelayerTransactionState.STATE_MINED.value, RelayerTransactionState.STATE_CONFIRMED.value],
            fail_state=RelayerTransactionState.STATE_FAILED.value,
            max_polls=30,
            poll_frequency=3000,
        )
        if not deploy_res:
            print("[redeem] Safe deploy failed")
            return False
        print("[redeem] Safe deployed")

    txns = build_redeem_txns(condition_ids)
    if dry_run:
        print(f"[redeem] Dry-run: built {len(txns)} redeem txns")
        return True

    print(f"[redeem] Submitting {len(txns)} redeem txns via relayer...")
    resp = client.execute(txns, metadata=f"Auto-claim {len(condition_ids)} conditions")
    result = client.poll_until_state(
        resp.transaction_id,
        states=[RelayerTransactionState.STATE_MINED.value, RelayerTransactionState.STATE_CONFIRMED.value],
        fail_state=RelayerTransactionState.STATE_FAILED.value,
        max_polls=40,          # longer window to avoid false timeouts
        poll_frequency=3000,   # 3s between polls
    )
    if result and result.get("transactionHash"):
        print(f"[redeem] Success: https://polygonscan.com/tx/{result.get('transactionHash')}")
        return True
    if result and result.get("state") == RelayerTransactionState.STATE_FAILED.value:
        print("[redeem] Redemption failed (relayer reported failure); check https://polymarket.com/activity")
        return False
    print("[redeem] Redemption pending/timeout; check https://polymarket.com/activity or polygonscan with the tx hash when available")
    return True  # treat timeout as non-fatal to avoid false failures


def main():
    parser = argparse.ArgumentParser(description="Redeem Polymarket winnings via relayer.")
    parser.add_argument("--env", dest="env_path", help="Path to .env (defaults to clob-client-main .env)")
    parser.add_argument("--dry-run", action="store_true", help="List redeemable positions and build txns only")
    parser.add_argument("--no-relayer", action="store_true", help="List redeemables but skip submit")
    parser.add_argument("--wallet", help="Override wallet/proxy address to check/redeem")
    parser.add_argument("--loop-interval", type=int, default=60, help="Seconds between polls (default 60s, runs indefinitely)")
    args = parser.parse_args()

    load_env(args.env_path)
    wallet = get_wallet_address(args.wallet)
    if not wallet:
        print("[redeem] No wallet configured (set POLYMARKET_PROXY_ADDRESS or POLYMARKET_WALLET_ADDRESS)")
        sys.exit(1)

    interval = max(5, args.loop_interval)

    loop_counter = 0
    while True:
        loop_counter += 1
        positions = fetch_redeemable_positions(wallet)
        if not positions:
            print(f"[redeem] No redeemable positions found. (loop #{loop_counter})")
        else:
            condition_ids = []
            total_value = 0.0
            for p in positions:
                cid = p.get("conditionId") or p.get("condition_id")
                if cid:
                    condition_ids.append(cid)
                total_value += extract_position_value(p)

            unique_condition_ids = list(dict.fromkeys(condition_ids))
            print("=" * 60)
            print(f"[redeem] {len(positions)} position(s) redeemable | conditions: {len(unique_condition_ids)}")
            if total_value > 0:
                print(f"[redeem] Est. value: ${total_value:.3f} USDC")
            else:
                print(f"[redeem] Est. value: unknown/0 (Data API did not provide payout)")
            print(f"[redeem] Wallet: {wallet}")
            print("=" * 60)

            if args.no_relayer:
                print("[redeem] no-relayer flag set; skipping submit.")
            else:
                ok = auto_claim(unique_condition_ids, dry_run=args.dry_run)
                if ok:
                    print("[redeem] Done")
                else:
                    print("[redeem] Failed")

        time.sleep(interval)


if __name__ == "__main__":
    main()

