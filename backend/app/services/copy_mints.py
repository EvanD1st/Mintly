"""Observe verified public SeaDrop mints; never replay another wallet's calldata."""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import uuid
from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address
from fastapi import HTTPException
from sqlalchemy import select, func, update
from web3.exceptions import Web3RPCError
from app.config import settings
from app.models import CopyWatch, CopyRule, CopyEvent, MintTask, MintAuthorization, Drop, MintStage, ActivityEvent, CopyCheck
from app.services import automatic
from app.services import copy_budget_wait
from app.services.mint_plans import aware
from app.services.seadrop_mint import decode_mint, verify_presale, ALLOW_SELECTOR, SIGNED_SELECTOR
from app.services.opensea import OpenSeaClient, OpenSeaUnavailable, CHAINS as OPENSEA_CHAINS
from app.services.signer.base import SEADROP_V1_ADDRESS, MINT_PUBLIC_SELECTOR
from app.services.parser import format_wei_to_eth
from app.services.automatic_fees import quote_gas, maximum_fee

from app.services.networks import NETWORKS, metadata, symbol, name
CHAINS = {n.chain_id: n.name for n in NETWORKS.values()}
TRANSFER = '0x' + keccak(text='Transfer(address,address,uint256)').hex()
SEADROP_MINT = '0x' + keccak(text='SeaDropMint(address,address,address,address,uint256,uint256,uint256,uint256)').hex()
ZERO_TOPIC = '0x' + '0' * 64


def funding_note(chain, paid=False):
    return f'Not enough {symbol(chain)} on {CHAINS.get(chain, "this network")} for {"mint + gas" if paid else "gas"}.'


def is_funding_note(note, chain):
    return note in (funding_note(chain), funding_note(chain, True), 'Insufficient funds for mint value and gas')


def budget_group(snapshot):
    group = snapshot.get('budget_group')
    if group is None:
        return None
    if (set(group) != {'id', 'budget_wei', 'members'} or str(uuid.UUID(group['id'])) != group['id']
            or not 0 < group['budget_wei'] < (2**63 if symbol(snapshot['chain_id'])=='ETH' else 10**24) or not 1 <= len(group['members']) <= 6
            or len(set(group['members'])) != len(group['members'])
            or any(str(uuid.UUID(member)) != member for member in group['members'])):
        raise ValueError('Invalid shared copy budget')
    return group


async def group_remaining(db, rule):
    group = budget_group(rule.snapshot)
    if group is None:
        return rule.budget_wei - rule.spent_wei - rule.reserved_wei
    members = (await db.scalars(select(CopyRule).where(CopyRule.id.in_(group['members'])))).all()
    if len(members) != len(group['members']) or any(
            m.user_id != rule.user_id or m.watch_id != rule.watch_id
            or symbol(m.chain_id) != symbol(rule.chain_id) or m.snapshot['wallet_id'] != rule.snapshot['wallet_id'] or budget_group(m.snapshot) != group for m in members):
        raise ValueError('Shared copy approval differs')
    return group['budget_wei'] - sum(m.spent_wei + m.reserved_wei for m in members)


async def funding_check(web3, execution, snapshot):
    value = int(execution['value'])
    balance = await web3.eth.get_balance(snapshot['account'], 'pending')
    if balance <= value:
        raise HTTPException(409, funding_note(snapshot['chain_id'], value > 0))
    tx = {'from': snapshot['account'], 'to': execution['target'], 'data': execution['data'], 'value': value}
    gas, price = await copy_gas_quote(web3, tx, snapshot['chain_id'], value > 0)
    fee = await maximum_fee(web3, tx, snapshot['chain_id'], gas, price)
    if balance < value + fee:
        raise HTTPException(409, funding_note(snapshot['chain_id'], value > 0))
    if fee > snapshot['fee_cap_wei'] or value + fee > snapshot['total_cap_wei']:
        raise HTTPException(409, f'Gas exceeds your spending limit on {CHAINS.get(snapshot["chain_id"], "this network")}.')


def balance_error(error):
    message = str(error).lower()
    return 'insufficient funds' in message or 'insufficient balance' in message


async def copy_gas_quote(web3, tx, chain, paid=False):
    try:
        return await quote_gas(web3, tx, chain)
    except Exception as error:
        if balance_error(error):
            raise HTTPException(409, funding_note(chain, paid)) from None
        raise


def accepts_price(rule,price):
    """Price selection is independent of stage eligibility; missing flag is legacy scope."""
    free,paid=rule.get('free_only',False),rule.get('paid_only',False)
    if type(free) is not bool or type(paid) is not bool or (free and paid):
        raise ValueError('Invalid copy price selection')
    if paid and rule['price_cap_wei']<=0:
        raise ValueError('Paid copying needs a positive approved price cap')
    return (not free or price==0) and (not paid or price>0)


def quantity_mode(rule):
    accepts_price(rule,0)  # Validate the immutable price selection independently of quantity.
    mode = rule.get('quantity_mode', 'fixed')
    if mode not in ('fixed', 'max_free','max_available') or (mode == 'max_free' and (
            not rule['free_only'] or rule['price_cap_wei'] != 0 or rule['quantity'] != 100)):
        raise ValueError('Unsupported or unapproved copy quantity mode')
    if mode=='max_available' and (rule['quantity']!=100 or rule['free_only']):
        raise ValueError('Maximum available requires independently approved quantity limits')
    return mode


def flexible_free_budget(rule):
    return rule.get('free_only') is True and rule['price_cap_wei'] == 0


def approved_task_caps(rule, snapshot):
    """A free task may narrow the approved ceiling; it cannot increase spending rights."""
    if flexible_free_budget(rule):
        return (snapshot['price_wei'] == 0
            and 0 < snapshot['fee_cap_wei'] == snapshot['total_cap_wei']
            <= min(rule['fee_cap_wei'], rule['total_cap_wei']))
    return (snapshot['fee_cap_wei'] == rule['fee_cap_wei']
        and (0 < snapshot['total_cap_wei'] <= rule['total_cap_wei']
            if quantity_mode(rule) == 'max_available' else snapshot['total_cap_wei'] == rule['total_cap_wei']))


def budget_note(chain, available, required, scope='Copy'):
    return (f'{scope} budget: {format_wei_to_eth(max(0, available))} {symbol(chain)} available; '
        f'this mint needs up to {format_wei_to_eth(required)} {symbol(chain)}. '
        'Open Copy > Manage to review the budget and gas limit.')


async def maximum_free_quantity(web3, observation, rule):
    """Remaining supported quantity, submitted only when its fee quote fits.

    Reads only the receiving wallet's stats. RPC/eligibility failures propagate;
    a successfully quoted fee above the limit skips the maximum mint.
    """
    if quantity_mode(rule) != 'max_free' or observation['price_wei'] != 0:
        raise ValueError('Maximum copying requires a verified zero-price mint')
    current = await public_stage(web3, observation['contract'])
    if any(current[k] != observation[k] for k in ('price_wei', 'start', 'end')):
        raise ValueError('Free public stage changed')
    account = to_checksum_address(rule['account'])
    minted, supply, maximum = decode(['uint256'] * 3, await web3.eth.call({
        'to': observation['contract'], 'data': keccak(text='getMintStats(address)')[:4]
        + encode(['address'], [account])}))
    ceiling = min(rule['quantity'], max(0, current['limit'] - minted), max(0, maximum - supply))
    balance = await web3.eth.get_balance(account, 'pending')
    if ceiling < 1:
        raise HTTPException(409, 'No remaining free mint allowance or supply.')
    if balance <= 0:
        raise HTTPException(409, funding_note(observation['chain_id']))
    base = dict(mint_kind='public', contract=observation['contract'], account=account,
        recipient=account, chain_id=observation['chain_id'], price_wei=0, price_cap_wei=0,
        start=current['start'], end=current['end'])

    async def fits(count):
        execution = await automatic.prepare_mint(web3, {**base, 'quantity': count})
        tx = {'from': account, 'to': execution['target'], 'data': execution['data'], 'value': 0}
        gas, price = await copy_gas_quote(web3, tx, observation['chain_id'])
        fee = await maximum_fee(web3, tx, observation['chain_id'], gas, price)
        if fee > balance:
            raise HTTPException(409, funding_note(observation['chain_id']))
        return fee <= rule['fee_cap_wei']

    if await fits(ceiling):
        return ceiling
    raise HTTPException(409, 'Maximum free mint exceeds your network-fee limit or available gas balance.')


async def maximum_available_quantity(web3,observation,rule):
    """Receiving-wallet maximum constrained by supply and the full approved fee ceiling."""
    current=await public_stage(web3,observation['contract'])
    if any(current[k]!=observation[k] for k in ('price_wei','start','end')):
        raise ValueError('Public stage changed')
    price=current['price_wei']
    if price>rule['price_cap_wei']:
        raise HTTPException(409,'Mint price is outside your copy limits.')
    minted,supply,maximum=decode(['uint256']*3,await web3.eth.call({'to':observation['contract'],
        'data':keccak(text='getMintStats(address)')[:4]+encode(['address'],[rule['account']])}))
    remaining=rule['total_cap_wei']-rule['fee_cap_wei']
    affordable=remaining//price if price else 100
    count=min(rule['quantity'],current['limit']-minted,maximum-supply,affordable)
    if count<1:
        raise HTTPException(409,'No mint quantity fits your wallet allowance, supply and spending limits.')
    return count


def enabled():
    if not settings.ENABLE_COPY_MINTS:
        raise HTTPException(409, 'Copy mints is not enabled on this server yet.')


def networks():
    result = []
    for chain, name in CHAINS.items():
        if chain in (31337,11155111) and chain != settings.AUTOMATIC_CHAIN_ID:
            continue
        try:
            automatic.enabled(chain)
            result.append(metadata(chain))
        except HTTPException:
            pass
    return result


def hex_value(value):
    return '0x' + bytes(value).hex()


async def public_stage(web3, contract, block='latest'):
    raw = await web3.eth.call({'to': SEADROP_V1_ADDRESS,
        'data': keccak(text='getPublicDrop(address)')[:4] + encode(['address'], [contract])}, block)
    price, start, end, limit, bps, restricted = decode(['uint80','uint48','uint48','uint16','uint16','bool'], raw)
    if not 0 < start < end or not 0 < limit or price >= 2**63:
        raise ValueError('No bounded public stage')
    return {'price_wei': price, 'start': start, 'end': end, 'limit': limit}


async def verify_source(web3, observation, *, minimum_confirmations=2):
    """Signer and observer independently check sender, calldata and ERC721 receipt."""
    if observation.get('source_pending') is True:
        from app.services.pending_copy import verify, PendingSourceChanged
        if not settings.ENABLE_PENDING_COPY:
            raise PendingSourceChanged(PendingSourceChanged.message)
        try:
            return await verify(web3, observation)
        except ValueError:
            raise PendingSourceChanged(PendingSourceChanged.message) from None
    tx = await web3.eth.get_transaction(observation['source_hash'])
    receipt = await web3.eth.get_transaction_receipt(observation['source_hash'])
    block = await web3.eth.get_block(receipt.blockNumber)
    source = observation['source_address'].lower()
    if (receipt.status != 1 or tx['from'].lower() != source
            or hex_value(receipt.blockHash) != observation['block_hash'] or block.hash != receipt.blockHash
            or receipt.blockNumber != observation['block_number']
            or block.timestamp != observation['timestamp']
            or await web3.eth.block_number - receipt.blockNumber + 1 < minimum_confirmations):
        raise ValueError('Source mint is not canonical or does not belong to the followed wallet')
    data = tx.get('input', tx.get('data'))
    data = data if isinstance(data, str) else hex_value(data)
    mint = decode_mint({'to': tx['to'], 'data': data, 'value': str(tx.value)},
        observation['contract'], source, observation['source_quantity'])
    if mint['kind'] != observation.get('mint_kind', 'public'):
        raise ValueError('Source mint method differs from the observed stage')
    topic = bytes.fromhex(source[2:].rjust(64, '0'))
    count = sum(1 for log in receipt.logs if log.address.lower() == observation['contract'].lower()
        and len(log.topics) == 4 and bytes(log.topics[0]) == bytes.fromhex(TRANSFER[2:])
        and bytes(log.topics[1]) == bytes(32) and bytes(log.topics[2]) == topic)
    if count != mint['quantity'] or tx.value != observation['price_wei'] * count:
        raise ValueError('Source receipt does not prove the specified NFT mint')
    historical = await public_stage(web3, observation['contract'], receipt.blockNumber) if mint['kind'] == 'public' else {
        'price_wei':mint['params'][0], 'start':mint['params'][2], 'end':mint['params'][3]}
    if any(historical[k] != observation[k] for k in ('price_wei', 'start', 'end')):
        raise ValueError('Source stage differs from the observed public stage')
    if mint['kind'] != 'public' and mint['params'][4] != observation.get('onchain_stage_index'):
        raise ValueError('Source whitelist stage index differs')
    return mint


async def observe(web3, chain, tx_hash, source, contract):
    tx = await web3.eth.get_transaction(tx_hash)
    data = tx.get('input', tx.get('data'))
    raw = bytes.fromhex(data.removeprefix('0x')) if isinstance(data, str) else bytes(data)
    if raw[:4].hex() not in (MINT_PUBLIC_SELECTOR, ALLOW_SELECTOR, SIGNED_SELECTOR):
        raise ValueError('Not a supported direct SeaDrop mint')
    values = decode(['address','address','address','uint256'], raw[4:132])
    if values[0].lower() != contract.lower():
        raise ValueError('NFT differs from mint calldata')
    if tx['from'].lower() != source.lower():
        raise ValueError('Transaction was not sent by the followed wallet')
    mint = decode_mint({'to': tx['to'], 'value': str(tx.value), 'data': '0x' + raw.hex()}, contract, source, values[3])
    receipt = await web3.eth.get_transaction_receipt(tx_hash)
    stage = await public_stage(web3, contract, receipt.blockNumber) if mint['kind'] == 'public' else {
        'price_wei':mint['params'][0], 'start':mint['params'][2], 'end':mint['params'][3],
        'limit':mint['params'][1], 'onchain_stage_index':mint['params'][4], 'mint_kind':mint['kind']}
    block = await web3.eth.get_block(receipt.blockNumber)
    observation = dict(chain_id=chain, chain=CHAINS[chain], contract=to_checksum_address(contract),
        source_hash=tx_hash, source_address=source, source_quantity=values[3],
        block_number=receipt.blockNumber, block_hash=hex_value(receipt.blockHash),
        timestamp=block.timestamp, **stage)
    await verify_source(web3, observation)
    try:
        raw_name = await web3.eth.call({'to': to_checksum_address(contract), 'data': keccak(text='name()')[:4], 'gas': 50000})
        name = decode(['string'], raw_name)[0] if len(raw_name) <= 2048 else ''
        name = ''.join(c for c in name if c.isprintable()).strip()[:150]
    except Exception:
        name = ''
    observation['name'] = name or 'Collection ' + contract[:8]
    return observation


async def prepare_presale_copy(web3, observation, rule):
    """Acquire the receiving wallet's proof/signature, never the followed wallet's."""
    if await web3.eth.get_balance(rule['account'], 'pending') <= 0:
        raise HTTPException(409, funding_note(observation['chain_id']))
    client = OpenSeaClient()
    try:
        slug = await client.collection_for_contract(observation['chain_id'], observation['contract'])
        async def build(quantity):
            status, transaction = await client.build_mint(slug, rule['account'], quantity)
            if status==422:
                from app.services.mint_diagnostics import MINT_REASONS
                reason=getattr(client,'last_mint_reason',None) or 'precondition_unknown'
                raise OpenSeaUnavailable(MINT_REASONS[reason],retry_after_seconds=60,mint_reason=reason)
            if status==409:
                raise OpenSeaUnavailable('Wallet-specific whitelist instructions are not available yet.',retry_after_seconds=60)
            if status != 200 or transaction is None:
                raise OpenSeaUnavailable('Whitelist mint preparation is temporarily unavailable.',retry_after_seconds=60)
            if OPENSEA_CHAINS.get(transaction.get('chain'), (None,))[0] != observation['chain_id']:
                raise HTTPException(409, 'Whitelist mint network could not be verified.')
            mint = decode_mint(transaction, observation['contract'], rule['account'], quantity)
            if (mint['kind'] != observation['mint_kind'] or mint['params'] is None
                    or mint['params'][2:5] != (observation['start'], observation['end'], observation['onchain_stage_index'])):
                raise HTTPException(409, 'Whitelist mint unavailable. Public mint fallback is disabled.')
            await verify_presale(web3, mint)
            return mint
        mode = quantity_mode(rule)
        mint = await build(1 if mode in ('max_free','max_available') else rule['quantity'])
        mint = await resize_presale(web3, observation, rule, mint)
        return mint, slug
    except OpenSeaUnavailable as error:
        if error.status in (400,404,409,422):
            raise HTTPException(409, 'Whitelist eligibility or mint data could not be verified for your wallet.') from None
        raise


async def resize_presale(web3, observation, rule, mint):
    mode = quantity_mode(rule)
    if mode in ('max_free','max_available') and (mint['params'][0] == 0 or mode=='max_available'):
        minted, supply, maximum = decode(['uint256'] * 3, await web3.eth.call({
            'to': observation['contract'], 'data': keccak(text='getMintStats(address)')[:4]
                + encode(['address'], [rule['account']])}))
        count = min(rule['quantity'], mint['params'][1] - minted, mint['params'][5] - supply, maximum - supply)
        if mint['params'][0]:
            count=min(count,(rule['total_cap_wei']-rule['fee_cap_wei'])//mint['params'][0])
        if count < 1:
            raise HTTPException(409, 'No whitelist mint allowance or supply remains.')
        if count != 1:
            # Quantity is not part of SeaDrop's signed/Merkle eligibility payload.
            # Reuse the receiving wallet's verified proof; never request a second signature.
            from app.services.seadrop_mint import BASE_TYPES,PARAM_TYPE
            values=[mint['contract'],mint['fee'],mint['wallet'],count,mint['params']]
            types=BASE_TYPES+[PARAM_TYPE]
            if mint['kind']=='allowlist':types+=['bytes32[]'];values+=[mint['proof']]
            else:types+=['uint256','bytes'];values+=[mint['salt'],mint['signature']]
            tx={'to':mint['execution']['target'],'value':str(mint['params'][0]*count),
                'data':'0x'+(ALLOW_SELECTOR if mint['kind']=='allowlist' else SIGNED_SELECTOR)+encode(types,values).hex()}
            mint=decode_mint(tx,observation['contract'],rule['account'],count)
            await verify_presale(web3,mint)
    return mint


async def drop_for(db, web3, observation, *, presale=None, slug=None):
    kind = observation.get('mint_kind', 'public')
    if kind != 'public' and presale is None:
        raise HTTPException(409, 'Enable eligible whitelist copying in Copy settings first.')
    current = await public_stage(web3, observation['contract']) if kind == 'public' else {
        'price_wei':observation['price_wei'], 'start':observation['start'], 'end':observation['end'], 'limit':observation['limit']}
    if any(current[k] != observation[k] for k in ('price_wei', 'start', 'end')):
        raise HTTPException(409, 'The observed public stage has changed. This mint cannot be copied.')
    block = await web3.eth.get_block('latest')
    if not current['start'] <= max(block.timestamp, int(datetime.now(timezone.utc).timestamp())) < current['end']:
        raise HTTPException(409, 'This public stage is no longer open.')
    parts = [observation['chain_id'], observation['contract'].lower(), current['start'], current['end']]
    if kind != 'public':
        parts += [kind, observation['onchain_stage_index']]
    key = automatic.digest(parts)
    drop = await db.get(Drop, key)
    if not drop:
        chain_slug = NETWORKS[observation['chain_id']].slug
        drop = Drop(id=key, name=observation['name'], chain=observation['chain'], chain_id=observation['chain_id'],
            contract_address=observation['contract'], mint_page_url=f'https://opensea.io/collection/{slug}' if slug else f'https://opensea.io/assets/{chain_slug}/{observation["contract"]}',
            site_label='Public SeaDrop', icon_name='gem', status_label='Public stage verified', status_kind='unknown',
            is_supported_integration=True, is_demo=False)
        db.add(drop)
        await db.flush()
        stage = MintStage(id=key, drop_id=key, stage_name=observation.get('phase_name') or ('Public' if kind == 'public' else 'Whitelist'),
            start_time_utc=datetime.fromtimestamp(current['start'], timezone.utc),
            end_time_utc=datetime.fromtimestamp(current['end'], timezone.utc), price_wei=current['price_wei'],
            price_eth_str=format_wei_to_eth(current['price_wei']), limit_per_wallet=current['limit'], eligibility_status='unknown')
        db.add(stage)
        await db.flush()
    else:
        stage = await db.get(MintStage, key)
        stage.limit_per_wallet = current['limit']
        if observation.get('phase_name'):
            stage.stage_name = observation['phase_name']
    return drop, stage


def stage_key(snapshot):
    parts = [snapshot['chain_id'], snapshot['account'].lower(), snapshot['contract'].lower(), snapshot['start'], snapshot['end']]
    if snapshot.get('mint_kind', 'public') != 'public':
        parts += [snapshot['mint_kind'], snapshot['onchain_stage_index']]
    return automatic.digest(parts)


async def no_mixed_stage_copy(db, snapshot, *, task_id=None):
    """Block queued/finished presale-public duplicates by address, network and collection."""
    rows = (await db.execute(select(MintTask, MintAuthorization).join(MintAuthorization,
        MintTask.authorization_id == MintAuthorization.id).where(
            MintAuthorization.snapshot['chain_id'].as_integer() == snapshot['chain_id'],
            func.lower(MintAuthorization.snapshot['account'].as_string()) == snapshot['account'].lower(),
            func.lower(MintAuthorization.snapshot['contract'].as_string()) == snapshot['contract'].lower()))).all()
    for task, auth in rows:
        other = auth.snapshot
        if task.id == task_id or not other:
            continue
        if task.status in ('failed','expired','disarmed') and not task.signed_tx_raw:
            continue
        if snapshot.get('copy_any_free_phase') or other.get('copy_any_free_phase') or snapshot.get('feed_approval_id') or other.get('feed_approval_id'):
            raise HTTPException(409, 'This wallet already has a pending or completed mint for this collection. No second mint was armed.')
        if not task.copy_stage_key:
            continue
        if (other['chain_id'] == snapshot['chain_id'] and other['account'].lower() == snapshot['account'].lower()
                and other['contract'].lower() == snapshot['contract'].lower()
                and (other['mint_kind'] == 'public') != (snapshot['mint_kind'] == 'public')):
            raise HTTPException(409, 'Whitelist copy already exists. Public mint skipped.' if snapshot['mint_kind'] == 'public'
                else 'Public copy already exists. Whitelist mint skipped.')


async def no_duplicate(db, snapshot):
    await no_mixed_stage_copy(db, snapshot)
    key = stage_key(snapshot)
    if await db.scalar(select(MintTask.id).where(MintTask.copy_stage_key == key).limit(1)):
        raise HTTPException(409, 'This receiving wallet already has a copy for this collection’s public stage.')
    # Prevent a followed signal from duplicating a separately armed mint plan.
    existing = (await db.execute(select(MintAuthorization).join(MintTask, MintTask.authorization_id == MintAuthorization.id)
        .where(MintAuthorization.wallet_id == snapshot['wallet_id'], MintTask.execution_mode == automatic.MODE,
               MintTask.status.not_in(['failed','expired','disarmed'])))).scalars().all()
    if any(a.snapshot and a.snapshot.get('mint_kind') == 'public' and stage_key(a.snapshot) == key for a in existing):
        raise HTTPException(409, 'This wallet already has an active or completed mint for this public stage.')
    return key


async def pause_rule(db, rule):
    rule.status = 'paused'
    waiting = (await db.scalars(select(CopyEvent).where(CopyEvent.watch_id == rule.watch_id,
        CopyEvent.status == 'detected', CopyEvent.task_id.is_(None),
        CopyEvent.phase_plan['rule_id'].as_string() == rule.id))).all()
    for event in waiting:
        event.status, event.note = 'skipped', 'Copying paused. No mint will be sent for this signal.'
        event.next_attempt_at = None
        event.last_error_category = 'copy_paused'
    tasks = (await db.execute(select(MintTask).where(MintTask.copy_rule_id == rule.id,
        MintTask.status.in_(['armed','preparing']), MintTask.signed_tx_raw.is_(None)))).scalars().all()
    for task in tasks:
        task.status = 'disarmed'
        await automatic.release_reservation(db, task)


async def arm_event(db, event, rule, web3):
    await automatic.require_running(db, rule.user_id)
    check=await db.get(CopyCheck,rule.watch_id)
    if check and check.active:
        return
    source, r = event.observation, rule.snapshot
    o = source
    from app.services import free_copy
    any_free = free_copy.enabled(r)
    if rule.status != 'active' or aware(rule.expires_at) <= datetime.now(timezone.utc):
        return
    from app.services.pending_copy import after_approval
    if not after_approval(o, rule.resume_after_block, r['approved_at']):
        return  # Recent history and paused intervals are never spent automatically.
    kind = o.get('mint_kind', 'public')
    if kind not in r.get('mint_kinds', ['public']):
        event.status, event.note = 'skipped', 'Whitelist copying is off. Enable it in Copy settings.'
        return
    flexible_free = flexible_free_budget(r)
    if quantity_mode(r)!='max_available' and not flexible_free:
        await copy_budget_wait.wait_if_reserved(db,rule,r['total_cap_wei'])
    if quantity_mode(r)=='max_available' or flexible_free:
        from app.models import AutomaticGrant,User
        from app.services.daily_budget import usage, limit_owner
        grant=await db.get(AutomaticGrant,rule.grant_id)
        user=await db.get(User,rule.user_id)
        ceiling=min(r['total_cap_wei'],rule.budget_wei-rule.spent_wei-rule.reserved_wei,
            await group_remaining(db,rule),grant.budget_wei-grant.spent_wei-grant.reserved_wei)
        owner=await limit_owner(db,user,symbol(rule.chain_id))
        if owner.daily_limit_wei is not None:
            daily=await usage(db,user.id,currency=symbol(rule.chain_id))
            ceiling=min(ceiling,owner.daily_limit_wei-sum(daily.values()))
            if owner.daily_limit_wei <= sum(daily.values()):
                from app.services.copy_budget_wait import wait_if_reserved
                await wait_if_reserved(db,rule,1)
                from app.services.daily_budget import LIMIT_NOTE
                raise HTTPException(429, LIMIT_NOTE)
        if ceiling <= 0:
            from app.services.copy_budget_wait import wait_if_reserved
            await wait_if_reserved(db,rule,1)
            event.status, event.note = 'skipped', budget_note(rule.chain_id, ceiling, r['total_cap_wei'], 'Available copy / wallet')
            return
        r={**r,'total_cap_wei':ceiling}
        if flexible_free:
            r={**r,'fee_cap_wei':min(r['fee_cap_wei'],ceiling)}
    await no_mixed_stage_copy(db, {'chain_id':o['chain_id'], 'account':r['account'], 'contract':o['contract'], 'mint_kind':kind, 'copy_any_free_phase':any_free})
    if not any_free and kind=='public' and not accepts_price(r,o['price_wei']):
        event.status,event.note='skipped','This is a free mint. Paid mints is selected.' if r.get('paid_only') else 'This is a paid mint. Free mints only is selected.'
        return
    if not any_free and kind == 'public' and o['price_wei'] > r['price_cap_wei']:
        event.status, event.note = 'skipped', 'Mint price is outside your copy limits.'
        return
    if r['total_cap_wei']<=r['fee_cap_wei'] and r['price_cap_wei']>0:
        event.status,event.note='skipped','No paid mint quantity fits the remaining spending budget.'
        return
    if rule.budget_wei - rule.spent_wei - rule.reserved_wei < r['total_cap_wei']:
        from app.services.copy_budget_wait import wait_if_reserved
        await wait_if_reserved(db,rule,r['total_cap_wei'])
        event.status, event.note = 'skipped', budget_note(rule.chain_id,
            rule.budget_wei - rule.spent_wei - rule.reserved_wei, r['total_cap_wei'])
        return
    if await group_remaining(db, rule) < r['total_cap_wei']:
        from app.services.copy_budget_wait import wait_if_reserved
        await wait_if_reserved(db,rule,r['total_cap_wei'])
        event.status, event.note = 'skipped', budget_note(rule.chain_id,
            await group_remaining(db, rule), r['total_cap_wei'], 'Shared copy')
        return
    verified_source = await verify_source(web3, o)
    if o.get('source_pending') is True and not after_approval(o, max(rule.resume_after_block,r['after_block']),r['approved_at'],verified_source):
        return
    mode = quantity_mode(r)
    presale, slug = None, None
    if any_free:
        o, presale, slug = await free_copy.select_phase(web3, source, rule)
        kind = o.get('mint_kind', 'public')
    if kind == 'public':
        drop, stage = await drop_for(db, web3, o)
        quantity = (await maximum_free_quantity(web3,o,r) if mode=='max_free' else
            await maximum_available_quantity(web3,o,r) if mode=='max_available' else r['quantity'])
        price = o['price_wei']
    else:
        if presale is None:
            presale, slug = await prepare_presale_copy(web3, o, r)
        quantity, price = presale['quantity'], presale['params'][0]
        drop, stage = await drop_for(db, web3, o, presale=presale, slug=slug)
        if not accepts_price(r,price):
            event.status,event.note='skipped','Your eligible whitelist mint is free. Paid mints is selected.' if r.get('paid_only') else 'Your eligible whitelist mint is paid. Free mints only is selected.'
            return
        if price > r['price_cap_wei']:
            event.status, event.note = 'skipped', 'Your whitelist price is outside your copy limits.'
            return
    if await web3.eth.get_balance(r['account'], 'pending') <= price * quantity:
        raise HTTPException(409, funding_note(o['chain_id'], price > 0))
    req = SimpleNamespace(native_symbol=symbol(rule.chain_id),plan_id=None, grant_id=rule.grant_id, wallet_id=r['wallet_id'], drop_id=drop.id,
        stage_id=stage.id, quantity=quantity, price_cap_eth=format_wei_to_eth(r['price_cap_wei']),
        fee_cap_eth=format_wei_to_eth(r['fee_cap_wei']), total_cap_eth=format_wei_to_eth(r['total_cap_wei']),
        expires_at=min(aware(rule.expires_at), aware(stage.end_time_utc)), mint_kind=kind,
        conditional_eligibility=False, onchain_stage_index=o.get('onchain_stage_index'))
    grant, s = await automatic.make_snapshot(db, req, rule.user_id, presale_mint=presale)
    s['copy_rule_id'], s['copy_source'] = rule.id, source
    if any_free:
        s['copy_any_free_phase'] = True
    if mode in ('max_free','max_available'):
        s['copy_quantity_mode'] = mode
    key = await no_duplicate(db, s)
    s['execution'] = presale['execution'] if presale else await automatic.prepare_mint(web3, s)
    await funding_check(web3, s['execution'], s)
    auth = MintAuthorization(id=str(uuid.uuid4()), wallet_id=r['wallet_id'], drop_id=drop.id, stage_id=stage.id,
        quantity=s['quantity'], max_price_per_token_wei=s['price_cap_wei'], max_fee_wei=s['fee_cap_wei'],
        total_spend_cap_wei=s['total_cap_wei'], recipient_address=s['account'],
        user_consent_text=('Execution under the existing copy approval, triggered by the followed wallet’s authenticated pending mint intent; '
            'the source transaction may fail or be cancelled.' if source.get('source_pending') is True else
            'Copy this followed wallet’s verified public mints within the approved immutable rule.'),
        authorized_at=datetime.fromtimestamp(r['approved_at'], timezone.utc), grant_id=grant.id, snapshot=s)
    db.add(auth)
    await db.flush()
    task = MintTask(id=str(uuid.uuid4()), authorization_id=auth.id, wallet_id=r['wallet_id'], drop_id=drop.id,
        stage_id=stage.id, copy_rule_id=rule.id, copy_stage_key=key, status='armed', is_demo=False,
        idempotency_key=automatic.digest(['copy', event.id, rule.id]), request_hash=automatic.digest(s),
        execution_mode=automatic.MODE, scheduled_for_utc=datetime.now(timezone.utc),
        expires_at_utc=datetime.fromtimestamp(s['expiry'], timezone.utc))
    db.add(task)
    await db.flush()
    rule.reserved_wei += s['total_cap_wei']
    grant.reserved_wei += s['total_cap_wei']
    from app.services.daily_budget import reserve
    await reserve(db,task,auth,rule.user_id)
    event.task_id, event.status, event.note = task.id, 'armed', None
    event.phase_plan = None
    db.add(ActivityEvent(user_id=rule.user_id, event_type='copy_armed', label='Copied mint armed',
        detail=f'{rule.id}: {task.id}', icon_name='gem', is_demo=False))


async def discover_watch(watch, chain):
    """Only RPC reads: independent wallets/networks may run concurrently."""
    previous = dict(watch.cursors.get(str(chain), {}))
    web3 = await automatic.provider_for(chain)
    observations = []
    try:
        confirmations = max(2, settings.COPY_ETHEREUM_SOURCE_CONFIRMATIONS) if chain == 1 else 2
        head = max(0, await web3.eth.block_number - (confirmations - 1))
        last = previous.get('block', max(0, head - 2000))
        if previous.get('hash') and hex_value((await web3.eth.get_block(last)).hash) != previous['hash']:
            last = max(0, last - 24)
        end = min(head, last + min(settings.COPY_SCAN_BLOCKS, NETWORKS[chain].log_span))
        if end > last:
            logs = await web3.eth.get_logs({'address': SEADROP_V1_ADDRESS, 'fromBlock': last + 1, 'toBlock': end,
                'topics': [SEADROP_MINT, None, '0x' + watch.address[2:].rjust(64, '0')]})
            if len(logs) > 1000:
                raise ValueError('Mint observation range too dense')
            seen = set()
            for log in logs:
                if len(log.topics) != 4:
                    continue
                tx_hash = hex_value(log.transactionHash)
                contract = to_checksum_address(bytes(log.topics[1])[-20:])
                if (tx_hash, contract.lower()) in seen:
                    continue
                seen.add((tx_hash, contract.lower()))
                try:
                    observations.append(await observe(web3, chain, tx_hash, watch.address, contract))
                except (ValueError, KeyError):
                    continue
                except Exception as error:
                    message = str(error).lower()
                    if isinstance(error, Web3RPCError) and (('historical state' in message and 'not available' in message)
                            or 'missing trie node' in message):
                        previous['history_note'] = 'Older source stages are outside this RPC’s retained state. Only verified source mints are counted or copied.'
                        continue
                    from app.services.opensea import OpenSeaUnavailable
                    if isinstance(error, OpenSeaUnavailable):
                        continue
                    raise
            previous = {'block': end, 'hash': hex_value((await web3.eth.get_block(end)).hash),
                'since_block': previous.get('since_block', last + 1),
                'since': previous.get('since', datetime.now(timezone.utc).isoformat()),
                'history_note': previous.get('history_note'),
                'checked_at': datetime.now(timezone.utc).isoformat(), 'source_confirmations': confirmations,
                'status': 'catching_up' if end < head else 'monitoring'}
        else:
            previous.update(checked_at=datetime.now(timezone.utc).isoformat(),
                source_confirmations=confirmations, status='monitoring')
        return previous, observations
    finally:
        await web3.provider.disconnect()


async def scan_watch(db, watch, chain):
    # No shared AsyncSession and no database mutation during parallel discovery.
    original = dict(watch.cursors.get(str(chain), {}))
    watch_id = watch.id
    await db.commit()
    try:
        import asyncio
        previous, observations = await asyncio.wait_for(discover_watch(watch, chain), timeout=45)
    except Exception:
        await automatic.invalidate_provider(chain)
        previous, observations = dict(original), []
        previous.update(checked_at=datetime.now(timezone.utc).isoformat(), status='unavailable')
    await automatic.lock_copy_observation(db)
    await db.refresh(watch)
    if watch.archived_at or chain not in watch.chains:
        return
    history = lambda value: {k:v for k,v in value.items() if not k.startswith('live_')}
    current = dict(watch.cursors.get(str(chain), {}))
    if history(current) != history(original):
        return  # Another process advanced this pair; never overwrite a newer cursor.
    for observation in observations:
        key = automatic.digest([watch_id, chain, observation['source_hash'], observation['contract'].lower()])
        existing = await db.get(CopyEvent, key)
        if not existing:
            db.add(CopyEvent(id=key, user_id=watch.user_id, watch_id=watch_id, observation=observation, status='detected'))
            await db.flush()
        elif existing.observation.get('source_pending') is True:
            existing.observation = observation
    watch.cursors = {**watch.cursors, str(chain): {**current, **previous,
        **{k:v for k,v in current.items() if k.startswith('live_')}}}
    watch.updated_at = datetime.now(timezone.utc)
    await db.flush()
    # Observation and reservations are committed independently for crash replay.
    await db.commit()
    if previous['status'] == 'unavailable':
        return
    from app.services.copy_checks import process
    await process(db,watch,chain)
    await db.commit()
    await process_copy_events(db,watch_id,chain)


async def process_copy_events(db,watch_id,chain):
    """Each observation commits independently; a provider deferral cannot roll back peers."""
    from app.services import mint_diagnostics
    from sqlalchemy import or_
    now=datetime.now(timezone.utc)
    recent_cutoff = now - timedelta(seconds=settings.COPY_EVENT_RECENCY_SECONDS)
    ids=(await db.scalars(select(CopyEvent.id).where(CopyEvent.watch_id==watch_id,
        CopyEvent.status=='detected',CopyEvent.task_id.is_(None),CopyEvent.observation['chain_id'].as_integer()==chain,
        CopyEvent.created_at >= recent_cutoff,
        or_(CopyEvent.next_attempt_at.is_(None),CopyEvent.next_attempt_at<=now)).order_by(
            CopyEvent.created_at.desc(),CopyEvent.id).limit(50))).all()
    await db.commit()
    web3=await automatic.provider_for(chain)
    try:
        for event_id in ids:
            await automatic.lock_execution(db)
            watch=await db.get(CopyWatch,watch_id,populate_existing=True)
            event=await db.get(CopyEvent,event_id,populate_existing=True)
            if not watch or watch.archived_at or chain not in watch.chains:
                await db.commit();return
            if not event or event.status!='detected' or event.task_id or event.observation['chain_id']!=chain:
                await db.commit();continue
            now=datetime.now(timezone.utc)
            if event.next_attempt_at and aware(event.next_attempt_at)>now:
                await db.commit();continue
            source_timestamp = event.observation.get('timestamp')
            if (event.observation.get('source_pending') is not True
                    and isinstance(source_timestamp, int)
                    and source_timestamp < int(recent_cutoff.timestamp())):
                event.status='skipped'
                event.note='Source activity was detected too late for automatic copying. No transaction sent.'
                event.next_attempt_at=None
                event.last_error_category='stale_event'
                event.last_checked_at=now
                await db.commit();continue
            rules=(await db.scalars(select(CopyRule).where(CopyRule.watch_id==watch_id,CopyRule.chain_id==chain,
                CopyRule.status=='active',CopyRule.expires_at>now))).all()
            if not rules:
                if event.phase_plan:
                    event.status, event.note = 'skipped', 'The copy approval ended or is inactive. No transaction sent.'
                    event.next_attempt_at = None
                    event.last_error_category = 'copy_approval_ended'
                    event.last_checked_at = now
                elif event.last_error_category != 'copy_not_enabled':
                    event.note = 'Watching only on this network. No active copy approval. Open Copy > Manage to enable copying.'
                    event.last_error_category = 'copy_not_enabled'
                    event.last_checked_at = now
                await db.commit();continue
            cursor = watch.cursors.get(str(chain), {})
            history_incomplete = cursor.get('status') in ('unavailable', 'catching_up')
            live_confirmed = event.observation.get('source_live_confirmed') is True
            if history_incomplete and not live_confirmed and event.observation.get('source_pending') is not True:
                event.next_attempt_at = now + timedelta(seconds=settings.COPY_HISTORY_RETRY_SECONDS)
                event.note = 'Historical source monitoring is still catching up. No transaction armed until the source is live-confirmed.'
                event.last_error_category = 'historical_monitoring_incomplete'
                event.last_checked_at = now
                await db.commit();continue
            from app.services import free_copy
            end=max(aware(free_copy.deadline(event,r)) for r in rules)
            if end<=now:
                event.status='skipped';event.note='The observed mint phase has ended. No transaction sent.'
                event.next_attempt_at=None;event.last_error_category='phase_ended';event.last_checked_at=now
                await db.commit();continue
            from app.services.pending_copy import after_approval
            if all(not after_approval(event.observation,r.resume_after_block,r.snapshot['approved_at']) for r in rules):
                event.status='skipped';event.note='Detected before this copy approval. No automatic mint authorized.'
                event.last_checked_at=datetime.now(timezone.utc);event.next_attempt_at=None;event.last_error_category='before_approval'
                await db.commit();continue
            for rule in rules:
                events=[]
                attempts=event.preparation_attempts+1
                try:
                    with mint_diagnostics.capture('','copy',event_id=event.id,owner_id=event.user_id) as events:
                        async with db.begin_nested():await arm_event(db,event,rule,web3)
                    event.last_error_category=None;event.last_upstream_status=None;event.next_attempt_at=None
                except copy_budget_wait.ReservationWait:
                    await db.refresh(event);await db.refresh(rule)
                    from app.services.copy_budget_wait import defer
                    defer(event,rule,min(end,aware(rule.expires_at)))
                except free_copy.PhaseWait as wait:
                    await db.refresh(event)
                    event.note, event.next_attempt_at = wait.note, wait.next_attempt
                    event.phase_plan = wait.plan
                    event.last_error_category = 'waiting_free_phase'
                except OpenSeaUnavailable as error:
                    await db.refresh(event);await db.refresh(rule)
                    checked=datetime.now(timezone.utc)
                    delay=max([error.retry_after_seconds or 0]+[e.get('retry_after_seconds') or 0 for e in events])
                    if error.mint_reason=='precondition_unknown':delay=max(delay,min(900,60*2**min(attempts-1,4)))
                    from app.services.copy_retry import next_copy_retry
                    event.next_attempt_at=next_copy_retry(checked,min(end,aware(rule.expires_at)),attempts,event.id,delay)
                    category=error.mint_reason or mint_diagnostics.category(mint_diagnostics.clean_events(events),503,error)
                    event.note=('Waiting: OpenSea rejected a mint precondition; its specific reason is unknown. ' if error.mint_reason=='precondition_unknown' else
                        'OpenSea rate limit is delaying mint instructions. ' if category=='upstream_rate_limited' else
                        'Waiting for wallet-specific mint instructions. ')+ 'Retry at '+(event.next_attempt_at+timedelta(hours=1)).strftime('%H:%M:%S WAT')+'.'
                    if error.mint_reason in mint_diagnostics.MINT_REASONS and error.mint_reason!='precondition_unknown':
                        event.status='skipped';event.next_attempt_at=None
                        event.note=funding_note(chain,int(event.observation['price_wei'])>0) if error.mint_reason=='insufficient_funds' else mint_diagnostics.MINT_REASONS[error.mint_reason]
                    event.last_error_category=category
                    event.last_upstream_status=next((e['http_status'] for e in reversed(events) if e.get('http_status') is not None),None)
                except HTTPException as error:
                    await db.refresh(event);await db.refresh(rule)
                    from app.services.daily_budget import LIMIT_NOTE
                    if error.status_code==429 and error.detail==LIMIT_NOTE:
                        try:
                            await copy_budget_wait.wait_if_reserved(db,rule,rule.snapshot['total_cap_wei'])
                        except copy_budget_wait.ReservationWait:
                            copy_budget_wait.defer(event,rule,min(end,aware(rule.expires_at)))
                        else:
                            event.status='skipped';event.note=LIMIT_NOTE;event.next_attempt_at=None;event.last_error_category='daily_limit'
                    elif error.status_code>=500 or error.status_code==429:
                        from app.services.copy_retry import next_copy_retry
                        event.next_attempt_at=next_copy_retry(datetime.now(timezone.utc),min(end,aware(rule.expires_at)),attempts,event.id)
                        event.note='Copy checks temporarily unavailable. Mintly will retry within this phase.'
                        event.last_error_category='temporary_checks_unavailable'
                    else:
                        event.status='skipped';event.note=str(error.detail);event.next_attempt_at=None;event.last_error_category='validation_rejected'
                except ValueError:
                    await db.refresh(event)
                    event.status='skipped';event.note='Stage, source receipt or receiving-wallet eligibility changed.'
                    event.next_attempt_at=None;event.last_error_category='validation_rejected'
                except Exception:
                    await db.refresh(event);await db.refresh(rule)
                    from app.services.copy_retry import next_copy_retry
                    event.next_attempt_at=next_copy_retry(datetime.now(timezone.utc),min(end,aware(rule.expires_at)),attempts,event.id)
                    event.note='Copy preparation temporarily unavailable. Mintly will retry within this phase.'
                    event.last_error_category='temporary_preparation_error'
                event.last_checked_at=datetime.now(timezone.utc)
                event.preparation_attempts=attempts
                event.upstream_events=mint_diagnostics.clean_events(events)
                event.last_upstream_status=next((e['http_status'] for e in reversed(event.upstream_events) if e.get('http_status') is not None),None)
                if event.task_id or event.status=='skipped' or event.next_attempt_at:break
            await db.commit()
    finally:await web3.provider.disconnect()


async def expire_stale_detected_events(db, now=None):
    """Terminalize old signals without deleting their audit history."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=settings.COPY_EVENT_RECENCY_SECONDS)
    result = await db.execute(update(CopyEvent).where(
        CopyEvent.status == 'detected', CopyEvent.task_id.is_(None),
        CopyEvent.created_at < cutoff).values(
            status='skipped',
            note='Source activity is older than the automatic-copy window. No transaction sent.',
            last_error_category='stale_event',
            next_attempt_at=None,
            last_checked_at=now,
            updated_at=now))
    return int(result.rowcount or 0)
