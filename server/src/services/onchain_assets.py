"""Explicit unit-preserving token forms for paper gas route validation.

The configured chain and address identify the route; this table only checks
whether provider metadata describes a supported form of the strategy asset.
It is not a token registry, proof of backing, address resolver or live-signing
allowlist. Never infer equivalence by removing prefixes/suffixes: staked,
yield-bearing and leveraged tokens can have different units and prices.

Keep additions explicit and documented in docs/confirmed-execution.md.
"""

TOKEN_FORMS: dict[str, frozenset[str]] = {
    "BTC": frozenset({"WBTC", "WBTC.E", "CBBTC", "BTC.B", "BTCB", "TBTC"}),
    "ETH": frozenset({"WETH", "WETH.E"}),
    "BNB": frozenset({"WBNB"}),
    "AVAX": frozenset({"WAVAX"}),
    "POL": frozenset({"WPOL"}),
    "MATIC": frozenset({"WMATIC"}),
    "XDAI": frozenset({"WXDAI"}),
    "DOGE": frozenset({"CBDOGE"}),
    "XRP": frozenset({"CBXRP"}),
    "ADA": frozenset({"CBADA"}),
    "LTC": frozenset({"CBLTC"}),
    "MEGA": frozenset({"CBMEGA"}),
    "HYPE": frozenset({"CBHYPE"}),
    "ZEC": frozenset({"CBZEC"}),
    # Explicit Avalanche bridge metadata; never accept arbitrary '.e' names.
    "1INCH": frozenset({"1INCH.E"}),
    "AAVE": frozenset({"AAVE.E"}),
    "BAT": frozenset({"BAT.E"}),
    "BUSD": frozenset({"BUSD.E"}),
    "BWARE": frozenset({"BWARE.E"}),
    "COMP": frozenset({"COMP.E"}),
    "CRV": frozenset({"CRV.E"}),
    "DAI": frozenset({"DAI.E"}),
    "GRT": frozenset({"GRT.E"}),
    "INFRA": frozenset({"INFRA.E"}),
    "LINK": frozenset({"LINK.E"}),
    "MKR": frozenset({"MKR.E"}),
    "SHIB": frozenset({"SHIB.E"}),
    "SNX": frozenset({"SNX.E"}),
    "SUSHI": frozenset({"SUSHI.E"}),
    "SWAP": frozenset({"SWAP.E"}),
    "UMA": frozenset({"UMA.E"}),
    "UNI": frozenset({"UNI.E"}),
    "USDT": frozenset({"USDT.E"}),
    "WBTC": frozenset({"WBTC.E"}),
    "WETH": frozenset({"WETH.E"}),
    "YFI": frozenset({"YFI.E"}),
    "ZRX": frozenset({"ZRX.E"}),
    "ALPHA": frozenset({"ALPHA.E"}),
    "WOO": frozenset({"WOO.E"}),
}


def represents(asset: str, token_symbol: str) -> bool:
    """Accept exact symbols or an explicit form; unknown/malformed names fail closed.

    Matching is directional: a WBTC strategy must not silently trade cbBTC.
    USDC intentionally has no aliases, preserving the settlement-token policy.
    """
    if not isinstance(asset, str) or not isinstance(token_symbol, str):
        return False
    asset, token_symbol = asset.strip().upper(), token_symbol.strip().upper()
    if not asset or not token_symbol:
        return False
    return token_symbol == asset or token_symbol in TOKEN_FORMS.get(asset, ())
