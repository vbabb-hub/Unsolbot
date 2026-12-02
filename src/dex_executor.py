import base64
import os
import time
import requests
from dataclasses import dataclass
from typing import List, Optional, Dict, Any

# Dipendenze per modalità LIVE: pip install solders base58
try:
    import base58
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction
    SOLANA_LIBS_AVAILABLE = True
except ImportError:
    SOLANA_LIBS_AVAILABLE = False

# Mint ufficiali Mainnet Solana
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

SOL_DECIMALS = 9
USDC_DECIMALS = 6

JUPITER_BASE_URL = "https://api.jup.ag/swap/v2"


@dataclass
class TradeResult:
    success: bool
    tx_signature: Optional[str]
    in_amount: float
    out_amount: float
    effective_price: float
    error: Optional[str] = None


class MultiRPCManager:
    """Gestisce una lista di RPC gratuiti con failover automatico su 429/timeout."""

    def __init__(self, rpc_urls: List[str], timeout: float = 8.0):
        self.rpc_urls = [u.strip() for u in rpc_urls if u.strip()]
        if not self.rpc_urls:
            self.rpc_urls = ["https://api.mainnet-beta.solana.com"]
        self.timeout = timeout
        self.current_index = 0

    def _ordered_endpoints(self) -> List[str]:
        return self.rpc_urls[self.current_index:] + self.rpc_urls[:self.current_index]

    def call_rpc(self, method: str, params: list) -> Dict[str, Any]:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        last_error = "Nessun RPC disponibile"

        for idx, url in enumerate(self._ordered_endpoints()):
            try:
                resp = requests.post(url, json=payload, timeout=self.timeout)
                if resp.status_code == 429:
                    last_error = f"Rate limit (429) su {url}"
                    continue
                resp.raise_for_status()
                data = resp.json()
                if "error" in data:
                    last_error = f"Errore RPC {url}: {data['error']}"
                    continue
                # Promuove l'endpoint funzionante come primario corrente
                self.current_index = self.rpc_urls.index(url)
                return data["result"]
            except Exception as exc:
                last_error = f"Timeout/Errore su {url}: {exc}"
                continue

        raise RuntimeError(f"Tutti gli RPC free hanno fallito ({method}): {last_error}")

    def get_sol_balance(self, pubkey: str) -> float:
        res = self.call_rpc("getBalance", [pubkey, {"commitment": "confirmed"}])
        return res["value"] / (10 ** SOL_DECIMALS)

    def get_usdc_balance(self, pubkey: str) -> float:
        res = self.call_rpc(
            "getTokenAccountsByOwner",
            [pubkey, {"mint": USDC_MINT}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
        accounts = res.get("value", [])
        if not accounts:
            return 0.0
        total = 0.0
        for acc in accounts:
            amount_info = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += float(amount_info.get("uiAmount") or 0.0)
        return total

    def send_raw_transaction(self, signed_tx_b64: str) -> str:
        return self.call_rpc(
            "sendTransaction",
            [signed_tx_b64, {"encoding": "base64", "skipPreflight": False, "maxRetries": 2}],
        )

    def confirm_signature(self, signature: str, max_wait_sec: int = 35) -> bool:
        deadline = time.time() + max_wait_sec
        while time.time() < deadline:
            res = self.call_rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
            status = res["value"][0]
            if status is not None:
                if status.get("err") is not None:
                    return False
                if status.get("confirmationStatus") in ("confirmed", "finalized"):
                    return True
            time.sleep(2.5)
        return False


class SolanaDexExecutor:
    """Esecutore unificato Paper / Live via Jupiter + Multi-RPC."""

    def __init__(
        self,
        mode: str = "paper",
        rpc_urls: Optional[List[str]] = None,
        private_key_b58: Optional[str] = None,
        jupiter_api_key: Optional[str] = None,
        min_sol_gas_reserve: float = 0.015,
        max_order_usd: float = 25.0,
    ):
        self.mode = mode.lower()
        self.min_sol_gas_reserve = min_sol_gas_reserve
        self.max_order_usd = max_order_usd
        self.jupiter_api_key = jupiter_api_key or os.getenv("JUPITER_API_KEY", "")
        self.rpc = MultiRPCManager(rpc_urls or os.getenv("SOLANA_RPC_URLS", "").split(","))
        self.keypair = None

        if self.mode == "live":
            if not SOLANA_LIBS_AVAILABLE:
                raise RuntimeError("Installa 'solders' e 'base58' per la modalità live.")
            pk = private_key_b58 or os.getenv("SOLANA_PRIVATE_KEY", "")
            if not pk:
                raise RuntimeError("SOLANA_PRIVATE_KEY mancante per modalità live.")
            self.keypair = Keypair.from_bytes(base58.b58decode(pk))

    @property
    def wallet_address(self) -> Optional[str]:
        return str(self.keypair.pubkey()) if self.keypair else None

    def _jup_headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.jupiter_api_key:
            headers["x-api-key"] = self.jupiter_api_key
        return headers

    def get_quote_only(self, input_mint: str, output_mint: str, amount_raw: int) -> Dict[str, Any]:
        resp = requests.get(
            f"{JUPITER_BASE_URL}/order",
            params={"inputMint": input_mint, "outputMint": output_mint, "amount": str(amount_raw)},
            headers=self._jup_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()

    def _execute_jupiter_swap(self, input_mint: str, output_mint: str, amount_raw: int) -> Dict[str, Any]:
        # 1. Richiede ordine con transazione pronta da firmare
        order_resp = requests.get(
            f"{JUPITER_BASE_URL}/order",
            params={
                "inputMint": input_mint,
                "outputMint": output_mint,
                "amount": str(amount_raw),
                "taker": self.wallet_address,
            },
            headers=self._jup_headers(),
            timeout=12,
        )
        order_resp.raise_for_status()
        order = order_resp.json()

        if order.get("errorCode") or not order.get("transaction"):
            raise RuntimeError(f"Ordine Jupiter rifiutato: {order}")

        # 2. Firma locale della VersionedTransaction
        raw_tx = VersionedTransaction.from_bytes(base64.b64decode(order["transaction"]))
        signed_tx = VersionedTransaction(raw_tx.message, [self.keypair])
        signed_b64 = base64.b64encode(bytes(signed_tx)).decode("utf-8")

        # 3. Invio tramite endpoint /execute di Jupiter (landing gestito)
        exec_resp = requests.post(
            f"{JUPITER_BASE_URL}/execute",
            json={"signedTransaction": signed_b64, "requestId": order["requestId"]},
            headers=self._jup_headers(),
            timeout=20,
        )
        exec_resp.raise_for_status()
        result = exec_resp.json()

        if result.get("status") != "Success":
            raise RuntimeError(f"Esecuzione Jupiter fallita: {result}")

        return {
            "signature": result.get("signature"),
            "inAmount": int(order["inAmount"]),
            "outAmount": int(order["outAmount"]),
        }

    def buy_sol_with_usdc(self, usd_amount: float, reference_price: float) -> TradeResult:
        if usd_amount > self.max_order_usd:
            return TradeResult(False, None, 0.0, 0.0, 0.0, f"Ordine ${usd_amount:.2f} oltre limite max ${self.max_order_usd:.2f}")

        if self.mode == "paper":
            sol_out = usd_amount / reference_price
            return TradeResult(True, "PAPER_BUY", usd_amount, sol_out, reference_price)

        # Controlli on-chain pre-acquisto
        sol_gas = self.rpc.get_sol_balance(self.wallet_address)
        if sol_gas < self.min_sol_gas_reserve:
            return TradeResult(False, None, 0.0, 0.0, 0.0, f"Gas SOL insufficiente ({sol_gas:.4f} < {self.min_sol_gas_reserve})")

        usdc_bal = self.rpc.get_usdc_balance(self.wallet_address)
        if usdc_bal < usd_amount:
            return TradeResult(False, None, 0.0, 0.0, 0.0, f"Saldo USDC insufficiente (${usdc_bal:.2f} < ${usd_amount:.2f})")

        amount_raw = int(round(usd_amount * (10 ** USDC_DECIMALS)))
        try:
            res = self._execute_jupiter_swap(USDC_MINT, SOL_MINT, amount_raw)
            in_usdc = res["inAmount"] / (10 ** USDC_DECIMALS)
            out_sol = res["outAmount"] / (10 ** SOL_DECIMALS)
            eff_price = in_usdc / out_sol if out_sol > 0 else reference_price
            return TradeResult(True, res["signature"], in_usdc, out_sol, eff_price)
        except Exception as exc:
            return TradeResult(False, None, 0.0, 0.0, 0.0, str(exc))

    def sell_sol_for_usdc(self, sol_amount: float, reference_price: float) -> TradeResult:
        if self.mode == "paper":
            usdc_out = sol_amount * reference_price
            return TradeResult(True, "PAPER_SELL", sol_amount, usdc_out, reference_price)

        sol_bal = self.rpc.get_sol_balance(self.wallet_address)
        if sol_bal - sol_amount < self.min_sol_gas_reserve:
            return TradeResult(False, None, 0.0, 0.0, 0.0, "Vendita bloccata per preservare riserva gas SOL")

        amount_raw = int(round(sol_amount * (10 ** SOL_DECIMALS)))
        try:
            res = self._execute_jupiter_swap(SOL_MINT, USDC_MINT, amount_raw)
            in_sol = res["inAmount"] / (10 ** SOL_DECIMALS)
            out_usdc = res["outAmount"] / (10 ** USDC_DECIMALS)
            eff_price = out_usdc / in_sol if in_sol > 0 else reference_price
            return TradeResult(True, res["signature"], in_sol, out_usdc, eff_price)
        except Exception as exc:
            return TradeResult(False, None, 0.0, 0.0, 0.0, str(exc))
