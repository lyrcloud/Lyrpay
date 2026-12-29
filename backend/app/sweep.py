import logging

from app import btc_rewards
from app.main import sweep_bank_deposits, sweep_charges, sweep_topups, sweep_withdrawals
from app.merchants import sweep_callbacks

logging.getLogger().setLevel(logging.INFO)


def handler(event, context):
    """Runs every 15 minutes (template.yaml SweepFunction)."""
    outcomes = {"withdrawals": sweep_withdrawals(), "topups": sweep_topups(), "charges": sweep_charges(), "callbacks": sweep_callbacks(),
                "bitcoinRewards": btc_rewards.sweep(), "bankDeposits": sweep_bank_deposits()}
    logging.info("Sweep: %s", outcomes)
    return outcomes
