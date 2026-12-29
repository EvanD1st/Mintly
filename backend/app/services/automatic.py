"""Custodial automatic execution: immutable intent, bounded budgets and real RPC.

Local chain and Sepolia; Robinhood requires a separate explicit opt-in.
"""
import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlparse
from pathlib import Path
import httpx

from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address
from fastapi import HTTPException
from sqlalchemy import select, update, text
from aiohttp import ClientTimeout
from web3 import AsyncWeb3
from web3.providers import AsyncHTTPProvider

from app.config import settings
from app.services.networks import symbol
from app.models import AutomaticGrant, AutomaticLock, Drop, MintStage, Wallet, MintTask, MintAuthorization, MintPlan
from app.services.mint_plans import aware
from app.services.opensea import OpenSeaClient, OpenSeaUnavailable, collection_slug, CHAINS, stage_schedule
from app.services.seadrop_mint import decode_mint, verify_presale
from app.services.signer.base import SEADROP_V1_ADDRESS, MINT_PUBLIC_SELECTOR

MODE = 'custodial_v1'
from app.services.mint_lifecycle import TERMINAL

log = logging.getLogger('mintly.rpc')
_PROVIDERS = {}
_PROVIDER_URLS = {}
_PROVIDER_LOCKS = {}
_PREFERRED_RPC = {}


class _ReusableHTTPProvider(AsyncHTTPProvider):
    """One long-lived HTTP provider per chain/process.

    Web3 8 creates a thread pool for every AsyncHTTPProvider. The normal
    disconnect method closes sessions but does not shut that pool down, so
    creating a provider per scan eventually exhausts the process thread limit.
    Callers may still invoke ``disconnect``; it is deliberately a no-op for
    the shared provider. ``close`` is used when the provider is retired.
    """

    async def disconnect(self):
        return None

    async def close(self):
        return await super().disconnect()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def rpc_for(chain_id):
    if chain_id == settings.AUTOMATIC_CHAIN_ID:
        return settings.AUTOMATIC_RPC
    from app.services.networks import NETWORKS
    network = NETWORKS.get(chain_id)
    return getattr(settings, network.rpc_setting) if network else ''


def rpc_candidates(chain_id):
    primary = rpc_for(chain_id)
    from app.services.networks import NETWORKS
    network = NETWORKS.get(chain_id)
    raw = getattr(settings, f'{network.rpc_setting}_FALLBACKS', '') if network else ''
    candidates = [u.strip() for u in str(raw or '').split(',') if u.strip()]
    result = []
    preferred = _PREFERRED_RPC.get(chain_id)
    for url in [preferred, primary, *candidates]:
        if url and url not in result:
            result.append(url)
    return result


def enabled(chain_id=None):
    chain_id = settings.AUTOMATIC_CHAIN_ID if chain_id is None else chain_id
    if not settings.ENABLE_CUSTODIAL_AUTOMATIC:
        raise HTTPException(409, 'Automatic custody is not enabled. A linked MetaMask address alone cannot sign automatically.')
    from app.services.networks import NETWORKS
    permitted = {n.chain_id: getattr(settings, n.opt_in) for n in NETWORKS.values() if n.opt_in}
    if chain_id not in (31337, 11155111) and not permitted.get(chain_id, False):
        raise HTTPException(409, 'Automatic execution is disabled for this network.')
    candidates = rpc_candidates(chain_id)
    if not candidates:
        raise HTTPException(409, 'No RPC endpoint is configured for this network.')
    parsed = urlparse(candidates[0])
    if chain_id == 31337:
        if parsed.hostname not in ('127.0.0.1', 'localhost', 'evm') or parsed.scheme != 'http':
            raise HTTPException(409, 'Local automatic execution requires an isolated local RPC.')
    elif any(urlparse(url).scheme != 'https' for url in candidates):
        raise HTTPException(409, 'Remote automatic execution requires HTTPS RPC.')


async def provider(chain_id=None):
    chain_id = settings.AUTOMATIC_CHAIN_ID if chain_id is None else chain_id
    enabled(chain_id)
    candidates = rpc_candidates(chain_id)
    reuse = settings.APP_ENV.lower() == 'production'
    if not reuse:
        errors = []
        last_error = None
        provider_class = AsyncWeb3.AsyncHTTPProvider
        for url in candidates:
            web3 = AsyncWeb3(provider_class(url, request_kwargs={'timeout': ClientTimeout(total=8)}))
            try:
                if await web3.eth.chain_id != chain_id:
                    raise ValueError('RPC chain mismatch')
                return web3
            except BaseException as error:
                last_error = error
                errors.append(f'{urlparse(url).netloc}: {type(error).__name__}')
                await web3.provider.disconnect()
                if isinstance(error, ValueError) and str(error) == 'RPC chain mismatch':
                    raise
        if isinstance(last_error, ValueError) and str(last_error) == 'RPC chain mismatch':
            raise last_error
        raise RuntimeError(f'All RPC endpoints unavailable for chain {chain_id}: {"; ".join(errors)}')
    cached = _PROVIDERS.get(chain_id)
    cached_url = _PROVIDER_URLS.get(chain_id)
    if cached is not None and cached_url in candidates:
        return cached
    lock = _PROVIDER_LOCKS.setdefault(chain_id, asyncio.Lock())
    async with lock:
        cached = _PROVIDERS.get(chain_id)
        cached_url = _PROVIDER_URLS.get(chain_id)
        if cached is not None and cached_url in candidates:
            return cached
        if cached is not None:
            _PROVIDERS.pop(chain_id, None)
            _PROVIDER_URLS.pop(chain_id, None)
            try:
                await cached.provider.close()
            except Exception:
                log.debug('RPC provider close failed chain=%s', chain_id, exc_info=True)
        errors = []
        last_error = None
        for url in candidates:
            web3 = AsyncWeb3(_ReusableHTTPProvider(url, request_kwargs={'timeout': ClientTimeout(total=8)}))
            try:
                if await web3.eth.chain_id != chain_id:
                    raise ValueError('RPC chain mismatch')
                _PROVIDERS[chain_id] = web3
                _PROVIDER_URLS[chain_id] = url
                _PREFERRED_RPC[chain_id] = url
                if url != candidates[0]:
                    log.warning('RPC failover selected chain=%s endpoint_index=%s', chain_id, candidates.index(url))
                return web3
            except BaseException as error:
                last_error = error
                errors.append(f'{urlparse(url).netloc}: {type(error).__name__}')
                await web3.provider.close()
                if isinstance(error, ValueError) and str(error) == 'RPC chain mismatch':
                    raise
        if isinstance(last_error, ValueError) and str(last_error) == 'RPC chain mismatch':
            raise last_error
        raise RuntimeError(f'All RPC endpoints unavailable for chain {chain_id}: {"; ".join(errors)}')


async def provider_for(chain_id):
    # Preserve the default provider boundary used by local integration fixtures.
    return await provider() if chain_id == settings.AUTOMATIC_CHAIN_ID else await provider(chain_id)


async def invalidate_provider(chain_id, web3=None):
    lock = _PROVIDER_LOCKS.setdefault(chain_id, asyncio.Lock())
    async with lock:
        current = _PROVIDERS.get(chain_id)
        if current is None or (web3 is not None and current is not web3):
            return
        _PROVIDERS.pop(chain_id, None)
        _PROVIDER_URLS.pop(chain_id, None)
        try:
            await current.provider.close()
        except Exception:
            log.debug('RPC provider close failed chain=%s', chain_id, exc_info=True)


async def shutdown_providers():
    for chain_id in list(_PROVIDERS):
        await invalidate_provider(chain_id)


async def signer_ready(grant_id):
    try:
        token = Path(settings.AUTOMATIC_SIGNER_TOKEN_FILE).read_text().strip()
        if len(token) < 32:
            raise ValueError()
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            result = await client.get(settings.AUTOMATIC_SIGNER_URL + f'/policies/{grant_id}/ready',
                headers={'Authorization': 'Bearer ' + token})
            result.raise_for_status()
    except Exception:
        raise HTTPException(409, 'The isolated signer has not confirmed this policy and keystore are ready. No task was armed.') from None


async def lock_execution(db):
    """Cross-process transaction lock. SQLite also takes a real write lock.

    Coarse serialization is intentional for the private deployment: both
    cancellation and the independent signer use this exact lock order.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
    await db.execute(insert(AutomaticLock).values(id=1, revision=0).on_conflict_do_nothing(index_elements=['id']))
    await db.execute(update(AutomaticLock).where(AutomaticLock.id == 1).values(revision=AutomaticLock.revision + 1))


async def lock_copy_observation(db):
    """Serialize observation/cursor writes without blocking mint execution."""
    if db.bind.dialect.name == 'postgresql':
        await db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': 73918421})
    else:
        # SQLite has no advisory-lock equivalent and already serializes writes
        # at the database level. Keep the old row lock so concurrent cursor
        # updates remain deterministic in local and CI environments.
        await lock_execution(db)


def wei(value):
    amount = Decimal(value) * 10**18
    if amount != amount.to_integral_value() or not 0 <= amount < 2**63:
        raise HTTPException(422, 'Amounts must be exact nonnegative wei within the supported range.')
    return int(amount)


def budget_wei(value, chain_id):
    """Wider lifetime budgets for HYPE/APE; individual transaction caps stay bounded."""
    from app.services.networks import symbol
    if symbol(chain_id) == 'ETH':
        return wei(value)
    import re
    from decimal import localcontext
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]{1,18})?', value):
        raise HTTPException(422, 'Enter an exact native amount with at most 18 decimals.')
    with localcontext() as context:
        context.prec = 50
        amount = Decimal(value) * 10**18
    if amount != amount.to_integral_value() or not 0 <= amount < 10**24:
        raise HTTPException(422, 'Native lifetime budgets must be below one million tokens.')
    return int(amount)


async def grant_for(db, grant_id, user_id):
    await require_running(db, user_id)
    grant = (await db.execute(select(AutomaticGrant).where(
        AutomaticGrant.id == grant_id, AutomaticGrant.user_id == user_id
    ).execution_options(populate_existing=True))).scalar_one_or_none()
    if grant is None:
        raise HTTPException(404, 'Automatic policy not found.')
    if grant.adapter != MODE:
        raise HTTPException(409, 'Unsupported automatic policy adapter or chain.')
    enabled(grant.chain_id)
    wallet = await db.get(Wallet, grant.wallet_id)
    if not wallet or wallet.archived_at:
        raise HTTPException(409, 'Wallet is unlinked. Add it again and approve a new policy.')
    if grant.status != 'enabled' or aware(grant.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(409, 'Automatic policy is disabled or expired. Renew it in the signer before arming.')
    return grant


async def require_running(db, user_id):
    from app.models import User
    user = await db.scalar(select(User).where(User.id == user_id).execution_options(populate_existing=True))
    if not user or not user.is_active or user.deleted_at or user.automation_paused:
        raise HTTPException(409, 'Automation is paused. Resume it in Settings before setting up a mint.')


async def make_snapshot(db, req, user_id, *, presale_mint=None):
    enabled()
    if not req.grant_id:
        raise HTTPException(409, 'MetaMask connection is not automatic signing authority. Configure a custodial signer policy first.')
    grant = await grant_for(db, req.grant_id, user_id)
    if req.plan_id:
        plan = await db.get(MintPlan, req.plan_id)
        if (not plan or plan.user_id != user_id or plan.archived_at
                or plan.wallet_id != req.wallet_id or plan.automatic_drop_id != req.drop_id
                or plan.automatic_stage_id != req.stage_id):
            raise HTTPException(409, 'Mint plan changed or was removed. Reopen its automatic review.')
    wallet = await db.get(Wallet, req.wallet_id)
    drop = await db.get(Drop, req.drop_id)
    stage = await db.get(MintStage, req.stage_id)
    if not wallet or wallet.archived_at or wallet.user_id != user_id or not drop or not stage or stage.drop_id != drop.id:
        raise HTTPException(404, 'Wallet, drop or selected stage not found.')
    if grant.wallet_id != wallet.id or grant.account.lower() != wallet.address.lower():
        raise HTTPException(409, 'Signer policy does not belong to this wallet.')
    from app.services.networks import require_currency
    require_currency(grant.chain_id,getattr(req,'native_symbol',None))
    if drop.chain_id != grant.chain_id or not drop.is_supported_integration or not drop.contract_address or drop.is_demo:
        raise HTTPException(409, 'Drop chain or contract integration is unsupported for this signer.')
    if not allows_collection(grant.scope, drop.contract_address) or req.mint_kind not in grant.scope['mint_kinds']:
        raise HTTPException(409, 'Contract or mint method is outside the signer policy.')
    deferred_stage=deferred_item=None
    if req.mint_kind != 'public' and req.conditional_eligibility and req.onchain_stage_index is None:
        if not req.guided or req.copy_event_id:
            raise HTTPException(409, 'A conditional presale needs a verified selected phase before arming.')
        from app.services.mint_stage_choice import deferred_presale
        deferred_stage,deferred_item=await deferred_presale(db,req,user_id)
    stage_price, stage_limit = stage.price_wei, stage.limit_per_wallet
    if deferred_item is not None:
        stage_limit=deferred_item['remaining']
        stage_price=int(deferred_item['price_wei'])
    if presale_mint is not None:
        p = presale_mint['params']
        if (req.mint_kind == 'public' or presale_mint['kind'] != req.mint_kind
                or presale_mint['wallet'].lower() != wallet.address.lower()
                or presale_mint['contract'].lower() != drop.contract_address.lower()
                or presale_mint['quantity'] != req.quantity or p[4] != req.onchain_stage_index
                or p[2:4] != (int(aware(stage.start_time_utc).timestamp()), int(aware(stage.end_time_utc).timestamp()))):
            raise HTTPException(409, 'Whitelist preparation differs from the receiving wallet or stage.')
        stage_price, stage_limit = p[0], p[1]
    if not stage.end_time_utc or not 1 <= req.quantity <= min(65535 if getattr(req,'feed_approval_id',None) else 100, stage_limit):
        raise HTTPException(409, 'Stage needs an exact end time and sufficient quantity limit.')
    start, end = aware(stage.start_time_utc), aware(stage.end_time_utc)
    expiry = aware(req.expires_at) if req.expires_at else min(end, aware(grant.expires_at))
    price = wei(req.price_cap_eth) if req.price_cap_eth is not None else stage_price
    fee = wei(req.fee_cap_eth)
    total = wei(req.total_cap_eth) if req.total_cap_eth is not None else price * req.quantity + fee
    if getattr(req,'feed_approval_id',None):
        from app.services.auto_arm_funding import fee_ceiling
        fee=fee_ceiling(drop.chain_id,fee)
        total=min(total,fee)  # Standing Auto-Arming approvals are free-only.
    if not max(datetime.now(timezone.utc), start) < expiry <= min(end, aware(grant.expires_at)):
        raise HTTPException(409, 'Submission expiry must fall within the stage and policy validity.')
    scheduled = getattr(req, 'scheduled_for_utc', None)
    execute_at = None
    if scheduled is not None:
        if scheduled.tzinfo is None:
            raise HTTPException(422, 'Mint time must include its time zone; Mintly displays WAT.')
        scheduled = aware(scheduled)
        # Round up fractional seconds rather than execute before the requested instant.
        from math import ceil
        execute_at = ceil(scheduled.timestamp())
        if (scheduled < start or scheduled <= datetime.now(timezone.utc)
                or execute_at >= int(expiry.timestamp())):
            raise HTTPException(409, 'Choose a future mint time within the stage and before the approval expires.')
    if price < stage_price or fee <= 0 or total < stage_price * req.quantity + fee:
        raise HTTPException(409, 'Mint price, gas budget or total ceiling is insufficient.')
    from app.services.auto_arm_funding import queued_amount
    required=await queued_amount(drop.chain_id,total) if getattr(req,'feed_approval_id',None) else total
    if total > int(grant.scope['max_task_wei']) or required > grant.budget_wei - grant.spent_wei - grant.reserved_wei:
        raise HTTPException(409, 'Automatic policy budget is insufficient, including pending reservations.')
    snapshot = {
        'plan_id': req.plan_id, 'user_id': user_id, 'wallet_id': wallet.id, 'account': to_checksum_address(wallet.address),
        'chain_id': drop.chain_id, 'chain': drop.chain, 'contract': to_checksum_address(drop.contract_address),
        'drop_id': drop.id, 'drop_name': drop.name, 'stage_id': stage.id, 'stage_name': stage.stage_name,
        'mint_kind': req.mint_kind, 'start': int(start.timestamp()), 'end': int(end.timestamp()),
        'expiry': int(expiry.timestamp()), 'quantity': req.quantity, 'price_wei': stage_price,
        'price_cap_wei': price, 'fee_cap_wei': fee, 'total_cap_wei': total,
        'recipient': to_checksum_address(wallet.address), 'mint_page_url': drop.mint_page_url,
        'conditional_eligibility': req.conditional_eligibility,
        'onchain_stage_index': req.onchain_stage_index,
    }
    if deferred_stage is not None:
        snapshot['selected_phase']=deferred_stage
        execute_at=max(execute_at or 0,int(start.timestamp()))
        if execute_at>=int(expiry.timestamp()):
            raise HTTPException(409,'The phase closes before the selected submission time.')
    if execute_at is not None:
        snapshot['execute_at'] = execute_at
    if getattr(req, 'copy_event_id', None):
        from app.models import CopyEvent
        from app.services.copy_mints import enabled as copy_enabled
        copy_enabled()
        event = await db.get(CopyEvent, req.copy_event_id)
        from app.models import CopyCheck
        check=await db.get(CopyCheck,event.watch_id) if event else None
        if check and check.active:
            raise HTTPException(409,'Check-only mode is on. Turn it off before reviewing a copy mint.')
        if not event or event.user_id != user_id or event.task_id:
            raise HTTPException(409, 'Copy observation is unavailable or already has a task.')
        o = event.observation
        if (snapshot['mint_kind'] != 'public' or o['chain_id'] != snapshot['chain_id']
                or o['contract'].lower() != snapshot['contract'].lower()
                or any(o[k] != snapshot[k] for k in ('price_wei','start','end'))):
            raise HTTPException(409, 'Copy review differs from the observed public stage.')
        snapshot['copy_source'] = o
    if getattr(req,'schedule_mode','fixed')=='phase_open':
        from app.services.phase_tracking import authorize,PhaseChanged
        try:await authorize(snapshot,db,req)
        except PhaseChanged as error:raise HTTPException(409,str(error)) from None
    if getattr(req,'feed_approval_id',None):
        from app.models import FeedMintApproval
        from app.services.feed_automation import quantity_allowed
        approval=await db.get(FeedMintApproval,req.feed_approval_id,populate_existing=True)
        if (not approval or approval.status!='active' or approval.user_id!=user_id or approval.grant_id!=grant.id
            or approval.wallet_id!=wallet.id or not quantity_allowed(approval.snapshot,req.quantity)
            or price!=0 or stage_price!=0 or not 0<total<=approval.snapshot['fee_cap_wei']
            or int(expiry.timestamp())>approval.snapshot['expiry'] or snapshot.get('schedule_mode')!='phase_open'):
            raise HTTPException(409,'This task exceeds its free-drop standing approval.')
        snapshot['feed_approval_id']=approval.id;snapshot['feed_source']=req.feed_source
    return grant, snapshot


def allows_collection(scope, contract):
    """Explicit task-selected scope; old fixed policies retain their exact allowlist.

    This only selects an NFT collection. The signer still independently decodes
    the pinned SeaDrop call and checks the persisted recipient/quantity/budget.
    Unknown modes and implicit empty allowlists must fail closed.
    """
    if scope.get('collection_scope') == 'reviewed_mints':
        return scope.get('contracts') == []
    if scope.get('collection_scope') is not None:
        return False
    return contract.lower() in [x.lower() for x in scope.get('contracts', [])]


async def validate_mint(web3, snapshot, transaction):
    s = snapshot
    mint = decode_mint(transaction, s['contract'], s['account'], s['quantity'])
    from app.services.mint_diagnostics import record_terms
    record_terms(s,mint)
    if mint['kind'] != s['mint_kind'] or int(mint['execution']['value']) != s['price_wei'] * s['quantity']:
        raise ValueError('Upstream selected a different mint method, stage or price')
    if s['price_wei'] > s['price_cap_wei'] or s['recipient'].lower() != s['account'].lower():
        raise ValueError('Price or recipient differs from authorization')
    if mint['kind'] == 'public':
        arg = encode(['address'], [s['contract']])
        raw = await web3.eth.call({'to': SEADROP_V1_ADDRESS, 'data': keccak(text='getPublicDrop(address)')[:4] + arg})
        price, start, end, limit, bps, restricted = decode(['uint80','uint48','uint48','uint16','uint16','bool'], raw)
        if (price, start, end) != (s['price_wei'], s['start'], s['end']) or limit < s['quantity']:
            if s.get('schedule_mode')=='phase_open' and price==s['price_wei'] and limit>=s['quantity']:
                from app.services.opensea import forget_drop
                forget_drop(collection_slug(s['mint_page_url']))
                raise OpenSeaUnavailable('The phase timing changed again. Waiting for a verified schedule update.',503,retry_after_seconds=5)
            raise ValueError('Public stage changed on chain')
        if restricted or bps:
            allowed = decode(['bool'], await web3.eth.call({'to': SEADROP_V1_ADDRESS,
                'data': keccak(text='getFeeRecipientIsAllowed(address,address)')[:4] + encode(['address','address'], [s['contract'], mint['fee']])}))[0]
            if not allowed:
                raise ValueError('Public fee recipient is not allowed')
        minted, supply, maximum = decode(['uint256'] * 3, await web3.eth.call({
            'to': s['contract'], 'data': keccak(text='getMintStats(address)')[:4] + encode(['address'], [s['account']])}))
        if minted + s['quantity'] > limit:
            raise OpenSeaUnavailable('This mint exceeds the receiving wallet’s remaining allowance.',409,mint_reason='wallet_limit')
        if supply + s['quantity'] > maximum:
            raise OpenSeaUnavailable('This mint exceeds the remaining collection supply.',409,mint_reason='supply_exhausted')
    else:
        if s.get('selected_phase'):
            from app.services.mint_stage_choice import pinned
            from app.services.phase_identity import schedule_matches
            from app.services.seadrop_mint import match_stage
            detail=await OpenSeaClient().get_drop(collection_slug(s['mint_page_url']))
            if (CHAINS.get(detail.get('chain'),(None,))[0]!=s['chain_id']
                    or detail['contract_address'].lower()!=s['contract'].lower()):
                raise OpenSeaUnavailable('The approved phase network or collection changed.',409)
            selected=match_stage(mint,stage_schedule(detail))
            if not schedule_matches(selected,s['selected_phase'],pinned):
                raise OpenSeaUnavailable('Mint instructions differ from the approved phase. No phase fallback is allowed.',409,mint_reason='wrong_phase')
        if s.get('onchain_stage_index') is not None and mint['params'][4] != s['onchain_stage_index']:
            raise ValueError('Upstream selected a different on-chain presale stage index')
        approved_limit=(s.get('selected_phase') or {}).get('wallet_total_limit')
        if approved_limit is not None and mint['params'][1]!=approved_limit:
            raise OpenSeaUnavailable('The approved wallet allowance changed. Review the phase again.',409,mint_reason='terms_changed')
        stage = SimpleNamespace(starts_at=datetime.fromtimestamp(s['start'], timezone.utc),
            ends_at=datetime.fromtimestamp(s['end'], timezone.utc), price_wei=s['price_wei'], stage_type='presale')
        await verify_presale(web3, mint, stage)
        # The preview displays this value, and Flutter returns it unchanged on arm.
        s['onchain_stage_index'] = mint['params'][4]
    return mint['execution']


async def prepare_mint(web3, snapshot):
    s = snapshot
    if s['mint_kind'] == 'public':
        arg = encode(['address'], [s['contract']])
        fees = decode(['address[]'], await web3.eth.call({'to': SEADROP_V1_ADDRESS,
            'data': keccak(text='getAllowedFeeRecipients(address)')[:4] + arg}))[0]
        fee = fees[0] if fees else '0x' + '0' * 40
        tx = {'to': SEADROP_V1_ADDRESS, 'value': str(s['price_wei'] * s['quantity']),
            'data': '0x' + MINT_PUBLIC_SELECTOR + encode(['address','address','address','uint256'],
                [s['contract'], fee, s['account'], s['quantity']]).hex()}
    else:
        client=OpenSeaClient()
        status, tx = await client.build_mint(collection_slug(s['mint_page_url']), s['account'], s['quantity'])
        if status != 200 or tx is None:
            raise client.mint_error(status)
        if CHAINS.get(tx.get('chain'), (None,))[0] != s['chain_id']:
            raise ValueError('Upstream mint chain mismatch')
    execution=await validate_mint(web3, s, tx)
    if s['mint_kind']!='public':
        from app.services.opensea import remember_verified_mint
        remember_verified_mint(collection_slug(s['mint_page_url']),s['account'],s['quantity'],tx,s['end'])
    return execution


async def release_reservation(db, task, actual=0):
    from app.services.daily_budget import settle
    await settle(db,task,actual)
    auth = await db.get(MintAuthorization, task.authorization_id)
    grant = await db.get(AutomaticGrant, auth.grant_id)
    from app.services.auto_arm_funding import held
    grant.reserved_wei -= await held(db,task,auth)
    grant.spent_wei += actual
    if task.copy_rule_id:
        from app.models import CopyRule
        rule = await db.get(CopyRule, task.copy_rule_id)
        rule.reserved_wei -= auth.total_spend_cap_wei
        rule.spent_wei += actual
        if rule.reserved_wei < 0:
            raise ValueError('Copy budget reservation invariant violated')
        if rule.spent_wei > rule.budget_wei or actual > auth.total_spend_cap_wei:
            rule.status = 'paused'
    if grant.chain_id in (8453,57073) and (grant.spent_wei > grant.budget_wei or actual > auth.total_spend_cap_wei):
        # Inclusion-time parent fees can change after a bounded submission.
        # Preserve the real charge and stop future signing rather than lose a receipt.
        grant.status = 'disabled'
        from app.models import CopyRule
        await db.execute(update(CopyRule).where(CopyRule.grant_id == grant.id,
            CopyRule.status.in_(['active','registering'])).values(status='paused'))
    elif grant.spent_wei > grant.budget_wei:
        raise ValueError('Budget accounting invariant violated')
    if grant.reserved_wei < 0:
        raise ValueError('Budget accounting invariant violated')


def public_grant(grant):
    expired = aware(grant.expires_at) <= datetime.now(timezone.utc)
    return {'id': grant.id, 'wallet_id': grant.wallet_id, 'account': grant.account,
        'chain_id': grant.chain_id, 'native_symbol':symbol(grant.chain_id), 'mode': grant.adapter,
        'status': 'expired' if expired else grant.status, 'expires_at': grant.expires_at,
        'budget_wei': str(grant.budget_wei), 'reserved_wei': str(grant.reserved_wei),
        'spent_wei': str(grant.spent_wei), 'remaining_wei': str(max(0, grant.budget_wei - grant.reserved_wei - grant.spent_wei)),
        'scope': grant.scope, 'enforcement': 'Custodial signer policy; not an on-chain wallet permission.'}
