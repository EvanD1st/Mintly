from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import datetime, timedelta, timezone
import json
import uuid

from eth_abi import encode
from eth_utils import keccak
import pytest
from fastapi import HTTPException

from app.config import settings
from app.services import automatic
from app.services.custody_accounts import inspect_account, verify_account
from app.services.automatic_fees import quote_gas
from app.services.automatic_signer import final_receipt
from app.services import automatic_signer
from app.services.custody import CustodyVault, private_write

ADDRESS = '0x' + '11' * 20
CODE = bytes.fromhex('ef0100' + '22' * 20)


@pytest.mark.parametrize('code', [b'\x60\x00', CODE[:-1], CODE+b'\x00', CODE])
async def test_unprovisioned_code_fails_closed(code):
    web3 = SimpleNamespace(eth=SimpleNamespace(get_code=AsyncMock(return_value=code)))
    with pytest.raises(ValueError):
        await verify_account(web3, {'account':ADDRESS})


@pytest.mark.parametrize('changed', ['delegation', 'implementation', 'empty', 'chained'])
async def test_changed_or_unsupported_delegate_rejected(changed):
    pin = {'mode':'eip7702-direct','delegation':'0x'+CODE.hex(),
        'delegate_code_hash':'0x'+keccak(b'\x00').hex()}
    actual_code = bytes.fromhex('ef0100'+'33'*20) if changed == 'delegation' else CODE
    implementation = {'implementation':b'\x60\x00', 'empty':b'', 'chained':CODE}.get(changed,b'\x00')
    web3 = SimpleNamespace(eth=SimpleNamespace(get_code=AsyncMock(side_effect=[actual_code,implementation])))
    with pytest.raises(ValueError):
        await verify_account(web3, {'account':ADDRESS,'account_adapter':pin})


async def test_nitro_quote_includes_positive_parent_fee_once():
    class Eth:
        @property
        async def gas_price(self): return 10
        estimate_gas = AsyncMock(return_value=100000)
        call = AsyncMock(return_value=encode(['uint64','uint64','uint256','uint256'],[120000,20000,12,100]))
    gas, price = await quote_gas(SimpleNamespace(eth=Eth()),
        {'from':ADDRESS,'to':ADDRESS,'value':0,'data':'0x1234'},4663)
    assert (gas,price)==(144000,15)
    assert gas*price == 2160000


async def test_robinhood_finality_waits_for_finalized_block(monkeypatch):
    monkeypatch.setattr(settings,'AUTOMATIC_CHAIN_ID',4663)
    receipt = SimpleNamespace(blockNumber=10,blockHash=b'h')
    class Eth:
        @property
        async def block_number(self): return 50
        get_transaction_receipt = AsyncMock(return_value=receipt)
        get_block = AsyncMock(side_effect=[SimpleNamespace(hash=b'h'),SimpleNamespace(number=9),
            SimpleNamespace(hash=b'h'),SimpleNamespace(number=10)])
    web3 = SimpleNamespace(eth=Eth())
    assert await final_receipt(web3,'hash') is None
    assert await final_receipt(web3,'hash') is receipt


def test_mainnet_needs_explicit_opt_in_and_https(monkeypatch):
    monkeypatch.setattr(settings,'ENABLE_CUSTODIAL_AUTOMATIC',True)
    monkeypatch.setattr(settings,'AUTOMATIC_CHAIN_ID',4663)
    monkeypatch.setattr(settings,'AUTOMATIC_RPC','https://example.com')
    monkeypatch.setattr(settings,'ENABLE_ROBINHOOD_AUTOMATIC',False)
    with pytest.raises(HTTPException): automatic.enabled()
    monkeypatch.setattr(settings,'ENABLE_ROBINHOOD_AUTOMATIC',True)
    automatic.enabled()
    monkeypatch.setattr(settings,'AUTOMATIC_RPC','http://example.com')
    with pytest.raises(HTTPException): automatic.enabled()


def test_rpc_candidates_include_configured_failover_and_prefer_healthy_endpoint(monkeypatch):
    monkeypatch.setattr(settings, 'RPC_ROBINHOOD', 'https://primary.example')
    monkeypatch.setattr(settings, 'RPC_ROBINHOOD_FALLBACKS', 'https://fallback.example, https://second.example')
    monkeypatch.delitem(automatic._PREFERRED_RPC, 4663, raising=False)
    assert automatic.rpc_candidates(4663) == [
        'https://primary.example', 'https://fallback.example', 'https://second.example']
    monkeypatch.setitem(automatic._PREFERRED_RPC, 4663, 'https://fallback.example')
    assert automatic.rpc_candidates(4663)[0] == 'https://fallback.example'


@pytest.mark.parametrize('chain_id', [1, 8453, 4663, 999, 33139, 57073])
async def test_adapter_update_detection_covers_enabled_evm_networks(monkeypatch, chain_id):
    grant = SimpleNamespace(id='grant', chain_id=chain_id, status='enabled',
        expires_at=datetime.now(timezone.utc) + timedelta(days=10), account=ADDRESS)
    policy = {'account': ADDRESS, 'account_adapter': {'mode': 'eoa'}}
    class Vault:
        def policy(self, _grant): return policy
        def account(self, _policy): return object()
    db = SimpleNamespace(get=AsyncMock(return_value=grant))
    web3 = SimpleNamespace(
        eth=SimpleNamespace(get_code=AsyncMock(side_effect=[CODE, CODE, b'\x60\x00'])),
        provider=SimpleNamespace(disconnect=AsyncMock()),
    )
    checked_chains = []
    monkeypatch.setattr(automatic, 'enabled', lambda chain: checked_chains.append(chain))
    monkeypatch.setattr(automatic, 'provider_for', AsyncMock(return_value=web3))
    monkeypatch.setattr(automatic_signer, 'CustodyVault', Vault)

    result = await automatic_signer.policy_adapter_status('grant', db)

    assert result == {'status': 'update_available', 'policy_id': 'grant', 'chain_id': chain_id}
    assert checked_chains == [chain_id]
    web3.provider.disconnect.assert_awaited_once()


async def test_generic_adapter_renewal_preserves_robinhood_policy_scope(monkeypatch, tmp_path):
    root, updates = tmp_path / 'vault', tmp_path / 'policy-updates'
    root.mkdir(mode=0o700); updates.mkdir(mode=0o700)
    grant_id, key_id = str(uuid.uuid4()), str(uuid.uuid4())
    expiry = (datetime.now(timezone.utc) + timedelta(days=10)).replace(microsecond=0)
    old_policy = {'grant_id': grant_id, 'key_id': key_id, 'user_id': 'user', 'wallet_id': 'wallet',
        'account': ADDRESS, 'chain_id': 4663, 'account_adapter': {'mode': 'eoa'},
        'contracts': [ADDRESS], 'mint_kinds': ['public'], 'budget_wei': 200,
        'max_task_wei': 100, 'expires_at': int(expiry.timestamp())}
    policy_path = root / f'{grant_id}.policy.json'
    private_write(policy_path, json.dumps(old_policy, sort_keys=True))
    grant = SimpleNamespace(id=grant_id, user_id='user', wallet_id='wallet', chain_id=4663,
        account=ADDRESS, status='enabled', expires_at=expiry, budget_wei=200,
        context_hash=automatic.digest(old_policy))
    monkeypatch.setattr(settings, 'CUSTODY_VAULT_DIR', str(root))
    monkeypatch.setattr(settings, 'CUSTODY_POLICY_UPDATES_DIR', str(updates))
    monkeypatch.setattr(settings, 'CUSTODY_PASSWORD_FILE', str(tmp_path / 'password'))
    monkeypatch.setattr(settings, 'CUSTODY_JOURNAL_FILE', str(tmp_path / 'journal.sqlite'))
    vault = CustodyVault()
    monkeypatch.setattr(vault, 'account', lambda _policy: object())
    db = SimpleNamespace(get=AsyncMock(return_value=grant), commit=AsyncMock(), rollback=AsyncMock())
    adapter = {'mode': 'eip7702-direct', 'delegation': '0x' + CODE.hex(),
        'delegate_code_hash': '0x' + ('ab' * 32)}
    web3 = SimpleNamespace(provider=SimpleNamespace(disconnect=AsyncMock()))
    monkeypatch.setattr(automatic, 'enabled', lambda chain: None)
    monkeypatch.setattr(automatic, 'provider_for', AsyncMock(return_value=web3))
    monkeypatch.setattr(automatic_signer, 'CustodyVault', lambda: vault)
    monkeypatch.setattr(automatic_signer, 'adapter_change_guard', AsyncMock())
    monkeypatch.setattr(automatic_signer, 'inspect_account', AsyncMock(return_value=adapter))
    monkeypatch.setattr(automatic_signer, 'verify_account', AsyncMock())
    result = await automatic_signer._renew_policy_adapter(grant_id, db)

    saved = json.loads(vault.policy_path(grant_id).read_text())
    assert result == {'status': 'ready', 'policy_id': grant_id, 'chain_id': 4663, 'changed': True}
    assert json.loads(policy_path.read_text()) == old_policy
    assert saved['account_adapter'] == adapter
    assert {key: saved[key] for key in ('contracts', 'mint_kinds', 'budget_wei', 'max_task_wei')} == {
        key: old_policy[key] for key in ('contracts', 'mint_kinds', 'budget_wei', 'max_task_wei')}
    assert json.loads(vault.policy_backup_path(grant_id, for_update=True).read_text()) == old_policy
    assert vault.policy(grant) == saved
    assert grant.context_hash == automatic.digest(saved)
    db.commit.assert_awaited_once()
