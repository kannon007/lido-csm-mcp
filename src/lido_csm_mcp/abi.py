"""Contract constants, minimal ABIs, and exact Decimal/wei helpers for Lido CSM v3."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from web3 import Web3

DEFAULT_RPCS: tuple[str, ...] = (
    "https://ethereum-rpc.publicnode.com",
    "https://eth.drpc.org",
    "https://mainnet.gateway.tenderly.co",
)

CSM_MODULES: dict[str, str] = {
    "0x01": "0xdA7dE2ECdDfccC6c3AF10108Db212ACBBf9EA83F",
    "0x02": "0x792Cd25e4aE3578375031FB55e048E163A804F7B",
}

CSM_DEPLOYMENTS = {
    1: CSM_MODULES,
    560048: {
        "0x01": "0x79CEf36D84743222f37765204Bec41E92a93E59d",
        "0x02": "0xbb7dd81FAC80f3Effa10eA8b973c15AE65a4CAf9",
    },
}

DEFAULT_CSM_ADDRESS = CSM_MODULES["0x01"]
MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

UINT256_MAX = (1 << 256) - 1
WQ_MIN_STETH_WITHDRAWAL_WEI = 100
WQ_MAX_STETH_WITHDRAWAL_WEI = 1000 * 10**18
WEI_PER_ETH = Decimal(10**18)

NODE_OPERATOR_FIELDS: tuple[str, ...] = (
    "total_added_keys",
    "total_withdrawn_keys",
    "total_deposited_keys",
    "total_vetted_keys",
    "stuck_validators_count",
    "depositable_validators_count",
    "target_limit",
    "target_limit_mode",
    "total_exited_keys",
    "enqueued_count",
    "manager_address",
    "proposed_manager_address",
    "reward_address",
    "proposed_reward_address",
    "extended_manager_permissions",
    "used_priority_queue",
)

NODE_OPERATOR_ABI_TYPES: list[str] = (
    ["uint32"] * 7 + ["uint8"] + ["uint32"] * 2 + ["address"] * 4 + ["bool", "bool"]
)

CSM_ABI: list[dict[str, Any]] = [
    {
        "name": "getType",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "bytes32"}],
    },
    {
        "name": "getInitializedVersion",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint64"}],
    },
    {
        "name": "getNodeOperatorsCount",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getActiveNodeOperatorsCount",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getStakingModuleSummary",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {"name": "totalExitedValidators", "type": "uint256"},
            {"name": "totalDepositedValidators", "type": "uint256"},
            {"name": "depositableValidatorsCount", "type": "uint256"},
        ],
    },
    {
        "name": "ACCOUNTING",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "FEE_DISTRIBUTOR",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "PARAMETERS_REGISTRY",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "EXIT_PENALTIES",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "STETH",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "QUEUE_LOWEST_PRIORITY",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "depositQueuePointers",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [
            {"name": "head", "type": "uint128"},
            {"name": "tail", "type": "uint128"},
        ],
    },
    {
        "name": "getTopUpQueue",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {"name": "enabled", "type": "bool"},
            {"name": "limit", "type": "uint256"},
            {"name": "length", "type": "uint256"},
            {"name": "head", "type": "uint256"},
        ],
    },
    {
        "name": "getTotalModuleStake",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getNodeOperator",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [
            {
                "type": "tuple",
                "components": [
                    {"name": "totalAddedKeys", "type": "uint32"},
                    {"name": "totalWithdrawnKeys", "type": "uint32"},
                    {"name": "totalDepositedKeys", "type": "uint32"},
                    {"name": "totalVettedKeys", "type": "uint32"},
                    {"name": "stuckValidatorsCount", "type": "uint32"},
                    {"name": "depositableValidatorsCount", "type": "uint32"},
                    {"name": "targetLimit", "type": "uint32"},
                    {"name": "targetLimitMode", "type": "uint8"},
                    {"name": "totalExitedKeys", "type": "uint32"},
                    {"name": "enqueuedCount", "type": "uint32"},
                    {"name": "managerAddress", "type": "address"},
                    {"name": "proposedManagerAddress", "type": "address"},
                    {"name": "rewardAddress", "type": "address"},
                    {"name": "proposedRewardAddress", "type": "address"},
                    {"name": "extendedManagerPermissions", "type": "bool"},
                    {"name": "usedPriorityQueue", "type": "bool"},
                ],
            }
        ],
    },
]

ACCOUNTING_ABI: list[dict[str, Any]] = [
    {
        "name": "getBondSummary",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [
            {"name": "current", "type": "uint256"},
            {"name": "required", "type": "uint256"},
        ],
    },
    {
        "name": "getClaimableBondShares",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getUnbondedKeysCount",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getUnbondedKeysCountToEject",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getRequiredBondForNextKeys",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}, {"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getBondCurveId",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        # amount is denominated in ETH/stETH wei, NOT shares.
        "name": "getLockedBondInfo",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [
            {
                "type": "tuple",
                "components": [
                    {"name": "amount", "type": "uint128"},
                    {"name": "until", "type": "uint128"},
                ],
            }
        ],
    },
    {
        "name": "isLockExpired",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "bool"}],
    },
    {
        "name": "getNodeOperatorBondInfo",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [
            {
                "type": "tuple",
                "components": [
                    {"name": "currentBond", "type": "uint256"},
                    {"name": "requiredBond", "type": "uint256"},
                    {"name": "lockedBond", "type": "uint256"},
                    {"name": "bondDebt", "type": "uint256"},
                    {"name": "pendingSharesToSplit", "type": "uint256"},
                ],
            }
        ],
    },
    {
        "name": "getClaimableRewardsAndBondShares",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "cumulativeFeeShares", "type": "uint256"},
            {"name": "rewardsProof", "type": "bytes32[]"},
        ],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "totalBondShares",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "hasSplits",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "bool"}],
    },
    {
        "name": "getFeeSplitTransfers",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "shares", "type": "uint256"},
        ],
        "outputs": [
            {
                "type": "tuple[]",
                "components": [
                    {"name": "recipient", "type": "address"},
                    {"name": "shares", "type": "uint256"},
                ],
            }
        ],
    },
    {
        "name": "getCustomRewardsClaimer",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "address"}],
    },
]

PARAMETERS_REGISTRY_ABI: list[dict[str, Any]] = [
    {
        "name": "QUEUE_LOWEST_PRIORITY",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
]

FEE_DISTRIBUTOR_ABI: list[dict[str, Any]] = [
    {
        "name": "treeRoot",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "bytes32"}],
    },
    {
        "name": "treeCid",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "string"}],
    },
    {
        "name": "totalClaimableShares",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "distributedShares",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "pendingSharesToDistribute",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getFeesToDistribute",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"type": "uint256"},
            {"type": "uint256"},
            {"type": "bytes32[]"},
        ],
        "outputs": [{"type": "uint256"}],
    },
]

STETH_ABI: list[dict[str, Any]] = [
    {
        "name": "getPooledEthByShares",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getSharesByPooledEth",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getLidoLocator",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "getBufferedEther",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getDepositableEther",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
]

LIDO_LOCATOR_ABI: list[dict[str, Any]] = [
    {
        "name": "stakingRouter",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "withdrawalQueue",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
]

WITHDRAWAL_QUEUE_ABI: list[dict[str, Any]] = [
    {
        "name": "unfinalizedStETH",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
]

STAKING_MODULE_STATUS: dict[int, str] = {
    0: "ACTIVE",
    1: "DEPOSITS_PAUSED",
    2: "STOPPED",
}

STAKING_ROUTER_ABI: list[dict[str, Any]] = [
    {
        "name": "getStakingModules",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {
                "type": "tuple[]",
                "components": [
                    {"name": "id", "type": "uint24"},
                    {"name": "stakingModuleAddress", "type": "address"},
                    {"name": "stakingModuleFee", "type": "uint16"},
                    {"name": "treasuryFee", "type": "uint16"},
                    {"name": "stakeShareLimit", "type": "uint16"},
                    {"name": "status", "type": "uint8"},
                    {"name": "name", "type": "string"},
                    {"name": "lastDepositAt", "type": "uint64"},
                    {"name": "lastDepositBlock", "type": "uint256"},
                    {"name": "exitedValidatorsCount", "type": "uint256"},
                    {"name": "priorityExitShareThreshold", "type": "uint16"},
                    {"name": "maxDepositsPerBlock", "type": "uint64"},
                    {"name": "minDepositBlockDistance", "type": "uint64"},
                    {"name": "withdrawalCredentialsType", "type": "uint8"},
                    {"name": "validatorsBalanceGwei", "type": "uint64"},
                ],
            }
        ],
    },
    {
        "name": "getStakingModuleSummary",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "uint256"}],
        "outputs": [
            {"name": "totalExitedValidators", "type": "uint256"},
            {"name": "totalDepositedValidators", "type": "uint256"},
            {"name": "depositableValidatorsCount", "type": "uint256"},
        ],
    },
]

STAKING_ROUTER_LEGACY_ABI: list[dict[str, Any]] = [
    {
        "name": "getStakingModules",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {
                "type": "tuple[]",
                "components": [
                    {"name": "id", "type": "uint24"},
                    {"name": "stakingModuleAddress", "type": "address"},
                    {"name": "stakingModuleFee", "type": "uint16"},
                    {"name": "treasuryFee", "type": "uint16"},
                    {"name": "stakeShareLimit", "type": "uint16"},
                    {"name": "status", "type": "uint8"},
                    {"name": "name", "type": "string"},
                    {"name": "lastDepositAt", "type": "uint64"},
                    {"name": "lastDepositBlock", "type": "uint256"},
                    {"name": "exitedValidatorsCount", "type": "uint256"},
                    {"name": "priorityExitShareThreshold", "type": "uint16"},
                    {"name": "maxDepositsPerBlock", "type": "uint64"},
                    {"name": "minDepositBlockDistance", "type": "uint64"},
                ],
            }
        ],
    },
]

STAKING_MODULE_V2_ABI: list[dict[str, Any]] = [
    {
        "name": "getTotalModuleStake",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "uint256"}],
    },
]

MULTICALL3_ABI: list[dict[str, Any]] = [
    {
        "name": "aggregate3",
        "type": "function",
        "stateMutability": "payable",
        "inputs": [
            {
                "name": "calls",
                "type": "tuple[]",
                "components": [
                    {"name": "target", "type": "address"},
                    {"name": "allowFailure", "type": "bool"},
                    {"name": "callData", "type": "bytes"},
                ],
            }
        ],
        "outputs": [
            {
                "name": "returnData",
                "type": "tuple[]",
                "components": [
                    {"name": "success", "type": "bool"},
                    {"name": "returnData", "type": "bytes"},
                ],
            }
        ],
    }
]

# Only include the 1-arg depositETH(uint256) overload to avoid ABI ambiguity.
ACCOUNTING_WRITE_ABI: list[dict[str, Any]] = [
    {
        "name": "depositETH",
        "type": "function",
        "stateMutability": "payable",
        "inputs": [{"name": "nodeOperatorId", "type": "uint256"}],
        "outputs": [],
    },
    {
        "name": "claimRewardsStETH",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "stETHAmount", "type": "uint256"},
            {"name": "cumulativeFeeShares", "type": "uint256"},
            {"name": "rewardsProof", "type": "bytes32[]"},
        ],
        "outputs": [{"name": "claimedShares", "type": "uint256"}],
    },
    {
        "name": "claimRewardsWstETH",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "wstETHAmount", "type": "uint256"},
            {"name": "cumulativeFeeShares", "type": "uint256"},
            {"name": "rewardsProof", "type": "bytes32[]"},
        ],
        "outputs": [{"name": "claimedWstETH", "type": "uint256"}],
    },
    {
        "name": "claimRewardsUnstETH",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "stETHAmount", "type": "uint256"},
            {"name": "cumulativeFeeShares", "type": "uint256"},
            {"name": "rewardsProof", "type": "bytes32[]"},
        ],
        "outputs": [{"name": "requestId", "type": "uint256"}],
    },
]

CSM_WRITE_ABI: list[dict[str, Any]] = [
    {
        "name": "proposeNodeOperatorManagerAddressChange",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "proposedAddress", "type": "address"},
        ],
        "outputs": [],
    },
    {
        "name": "confirmNodeOperatorManagerAddressChange",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "nodeOperatorId", "type": "uint256"}],
        "outputs": [],
    },
    {
        "name": "resetNodeOperatorManagerAddress",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "nodeOperatorId", "type": "uint256"}],
        "outputs": [],
    },
    {
        "name": "proposeNodeOperatorRewardAddressChange",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "proposedAddress", "type": "address"},
        ],
        "outputs": [],
    },
    {
        "name": "confirmNodeOperatorRewardAddressChange",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "nodeOperatorId", "type": "uint256"}],
        "outputs": [],
    },
    {
        "name": "changeNodeOperatorRewardAddress",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "nodeOperatorId", "type": "uint256"},
            {"name": "newAddress", "type": "address"},
        ],
        "outputs": [],
    },
]


def eth_to_wei(amount: str | Decimal | int | float) -> int:
    """Convert an ETH amount to exact integer wei using Decimal arithmetic.

    Rejects bool, None, non-finite values, values <= 0, and precision finer than 1 wei
    (> 18 fractional decimal places).
    """
    if isinstance(amount, bool) or amount is None:
        raise ValueError(f"Invalid ETH amount: {amount!r}")
    if not isinstance(amount, (str, Decimal, int, float)):
        raise ValueError(f"Unsupported ETH amount type: {type(amount).__name__}")

    raw = str(amount).strip()
    if not raw:
        raise ValueError("ETH amount must not be empty")

    try:
        dec = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid ETH amount: {amount!r}") from exc

    if not dec.is_finite():
        raise ValueError(f"ETH amount must be finite: {amount!r}")
    if dec <= 0:
        raise ValueError(f"ETH amount must be > 0: {amount!r}")
    if dec.adjusted() > 60:
        raise ValueError(f"ETH amount exceeds uint256 wei range: {amount!r}")

    wei_dec = dec * WEI_PER_ETH
    if wei_dec != wei_dec.to_integral_value():
        raise ValueError(
            f"ETH amount exceeds 18 fractional decimal places (sub-wei precision): {amount!r}"
        )

    wei_int = int(wei_dec.to_integral_value())
    if wei_int > UINT256_MAX:
        raise ValueError(f"ETH amount exceeds uint256 wei maximum: {amount!r}")
    return wei_int


def is_zero_address(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return True
    return value.strip().lower() == ZERO_ADDRESS.lower()


def wei_to_eth_decimal(wei: int) -> Decimal:
    """Convert an integer wei value to an exact Decimal ETH value."""
    if isinstance(wei, bool) or not isinstance(wei, int):
        raise ValueError(f"wei must be an integer, got {type(wei).__name__}")
    return Decimal(wei) / WEI_PER_ETH


def wei_to_eth_str(wei: int, decimals: int = 6) -> str:
    """Format an integer wei value as a fixed-precision ETH decimal string."""
    if isinstance(decimals, bool) or not isinstance(decimals, int) or decimals < 0:
        raise ValueError(f"decimals must be a non-negative integer, got {decimals!r}")
    quantum = Decimal(1) if decimals == 0 else Decimal(10) ** -decimals
    quantized = wei_to_eth_decimal(wei).quantize(quantum, rounding=ROUND_HALF_UP)
    return format(quantized, "f")


def wei_to_eth(wei: int) -> float:
    """Convert an integer wei value to an ETH float quantized to 6 decimal places."""
    return float(wei_to_eth_decimal(wei).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


class ModuleNetworkError(ValueError):
    """A module selection cannot be used on the connected chain."""


def normalize_module(module: str) -> str:
    """Validate input without binding an alias before RPC network discovery."""
    cleaned = module.strip() if isinstance(module, str) else ""
    if cleaned.lower() in CSM_MODULES:
        return cleaned.lower()
    if Web3.is_address(cleaned):
        return Web3.to_checksum_address(cleaned)
    raise ValueError(
        f"Unknown CSM module or invalid address: {module!r}. "
        "Use '0x01', '0x02', or a valid 0x address."
    )


def resolve_csm_address(module: str = "0x01", *, chain_id: int = 1) -> str:
    """Resolve aliases only for a known deployment. Raw custom addresses remain explicit."""
    ref = normalize_module(module)
    if ref in CSM_MODULES:
        if chain_id not in CSM_DEPLOYMENTS:
            raise ModuleNetworkError(f"No CSM aliases for chain {chain_id}. Supply a full address.")
        return Web3.to_checksum_address(CSM_DEPLOYMENTS[chain_id][ref])
    if chain_id in CSM_DEPLOYMENTS:
        for network, deployments in CSM_DEPLOYMENTS.items():
            if network != chain_id and ref in deployments.values():
                raise ModuleNetworkError(
                    f"Module belongs to chain {network}, RPC reports {chain_id}. Check ETH_RPC_URL."
                )
    return ref


def parse_node_operator_tuple(raw: tuple[Any, ...]) -> dict[str, Any]:
    """Convert the 16-field CSModule.getNodeOperator tuple into a structured dict."""
    if len(raw) != len(NODE_OPERATOR_FIELDS):
        raise ValueError(
            f"Expected {len(NODE_OPERATOR_FIELDS)}-field NodeOperator tuple, got {len(raw)}"
        )
    data = dict(zip(NODE_OPERATOR_FIELDS, raw, strict=True))
    for addr_key in (
        "manager_address",
        "proposed_manager_address",
        "reward_address",
        "proposed_reward_address",
    ):
        data[addr_key] = Web3.to_checksum_address(data[addr_key])
    data["extended_manager_permissions"] = bool(data["extended_manager_permissions"])
    data["used_priority_queue"] = bool(data["used_priority_queue"])
    return data


def encode_contract_call(contract: Any, fn_name: str, args: list[Any]) -> bytes:
    """Encode a contract function call into raw bytes."""
    hex_data = encode_contract_call_hex(contract, fn_name, args)
    return bytes.fromhex(hex_data[2:])


def encode_contract_call_hex(contract: Any, fn_name: str, args: list[Any]) -> str:
    """Encode a contract function call into a 0x-prefixed hex string."""
    data = contract.encode_abi(abi_element_identifier=fn_name, args=args)
    return data if data.startswith("0x") else f"0x{data}"
