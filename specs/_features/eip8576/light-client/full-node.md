# EIP-8576 Light Client -- Full Node

*Note*: This document is a work-in-progress for researchers and implementers.

<!-- mdformat-toc start --slug=github --no-anchors --maxlevel=6 --minlevel=2 -->

- [Introduction](#introduction)
- [Helpers](#helpers)
  - [`get_randao_mix_for_epoch`](#get_randao_mix_for_epoch)
  - [`block_to_light_client_core_header`](#block_to_light_client_core_header)
- [Deriving light client data](#deriving-light-client-data)
  - [`create_attesting_set_summary`](#create_attesting_set_summary)
  - [`create_core_snapshot`](#create_core_snapshot)
  - [`create_light_client_core_bootstrap`](#create_light_client_core_bootstrap)
  - [`create_light_client_head_confirmation`](#create_light_client_head_confirmation)
  - [`create_core_delta`](#create_core_delta)
  - [`create_empty_head_confirmation`](#create_empty_head_confirmation)
  - [`create_finality`](#create_finality)
  - [`create_light_client_core_update`](#create_light_client_core_update)
  - [`create_core_vote_certificate`](#create_core_vote_certificate)
  - [`create_light_client_core_skip`](#create_light_client_core_skip)

<!-- mdformat-toc end -->

## Introduction

This document provides helper functions to enable full nodes to serve light
client data under PQ Orbit. Serving it is optional, as it is for the Altair
light client protocol. A node that serves it uses the containers of the
[sync protocol](./sync-protocol.md).

A node that serves set updates and bootstraps keeps the `CoreMembers` of every
attesting set it holds, computed by `compute_core_members` in
`process_attesting_set_update` or `initialize_attesting_sets` when the set was
fixed: the effective balances and slashed status of core members can change
after that, so the members cannot always be recomputed from a later state.

## Helpers

### `get_randao_mix_for_epoch`

```python
def get_randao_mix_for_epoch(state: BeaconState, epoch: Epoch) -> Bytes32:
    """
    Return the randao mix that seeds the attestation committees of ``epoch``.
    """
    return get_randao_mix(
        state, Epoch(epoch + EPOCHS_PER_HISTORICAL_VECTOR - MIN_SEED_LOOKAHEAD - 1)
    )
```

### `block_to_light_client_core_header`

```python
def block_to_light_client_core_header(block: SignedBeaconBlock) -> LightClientCoreHeader:
    """
    Return the light client header of ``block``, with the ``parent_block_hash``
    of its payload bid and the branch that proves it.
    """
    return LightClientCoreHeader(
        beacon=BeaconBlockHeader(
            slot=block.message.slot,
            proposer_index=block.message.proposer_index,
            parent_root=block.message.parent_root,
            state_root=block.message.state_root,
            body_root=hash_tree_root(block.message.body),
        ),
        execution_block_hash=block.message.body.signed_execution_payload_bid.message.parent_block_hash,
        execution_branch=ExecutionBlockHashBranch(
            data=compute_merkle_proof(block.message.body, EXECUTION_BLOCK_HASH_GINDEX_IZAR)
        ),
    )
```

## Deriving light client data

### `create_attesting_set_summary`

```python
def create_attesting_set_summary(attesting_set: AttestingSet) -> AttestingSetSummary:
    """
    Return the summary of ``attesting_set``, with the core list replaced by
    its hash tree root.
    """
    return AttestingSetSummary(
        epoch=attesting_set.epoch,
        core_list_root=hash_tree_root(attesting_set.core),
        orbit=attesting_set.orbit,
        orbit_candidate_count=attesting_set.orbit_candidate_count,
        core_root=attesting_set.core_root,
    )
```

### `create_core_snapshot`

```python
def create_core_snapshot(
    state: BeaconState, epoch: Epoch, core_members: CoreMembers
) -> CoreSnapshot:
    """
    Return the snapshot of the attesting set of ``epoch`` held by ``state``,
    with ``core_members`` the members the set commits to.
    """
    attesting_set = get_attesting_set(state, epoch)
    assert hash_tree_root(core_members) == attesting_set.core_root
    return CoreSnapshot(
        attesting_set=create_attesting_set_summary(attesting_set),
        attesting_set_branch=AttestingSetBranch(
            data=compute_merkle_proof(state, get_attesting_set_gindex(epoch))
        ),
        core_members=core_members,
        randao_mix=get_randao_mix_for_epoch(state, epoch),
        randao_mix_branch=RandaoMixBranch(
            data=compute_merkle_proof(state, get_randao_mix_gindex(epoch))
        ),
    )
```

### `create_light_client_core_bootstrap`

```python
def create_light_client_core_bootstrap(
    state: BeaconState, block: SignedBeaconBlock, core_members: CoreMembers
) -> LightClientCoreBootstrap:
    """
    Return the bootstrap for ``block``, whose post-state is ``state``, with
    ``core_members`` those of the core of the block's epoch.
    """
    assert compute_epoch_at_slot(state.slot) >= IZAR_FORK_EPOCH

    assert state.slot == state.latest_block_header.slot
    header = state.latest_block_header.copy()
    header.state_root = hash_tree_root(state)
    assert hash_tree_root(header) == hash_tree_root(block.message)

    return LightClientCoreBootstrap(
        header=block_to_light_client_core_header(block),
        snapshot=create_core_snapshot(
            state, compute_epoch_at_slot(block.message.slot), core_members
        ),
    )
```

### `create_light_client_head_confirmation`

*Note*: The node collects the single attestations of the attestation subnet. For
a block, it takes the votes of core members for that block or a descendant of
it, groups them by `AttestationData` and orders them by position in the core
members. Votes of slashed members add no weight and are left out. It SHOULD
prefer the votes of the heaviest members until the threshold is reached, so the
confirmation stays small.

```python
def create_light_client_head_confirmation(
    attested_header: LightClientCoreHeader,
    head_chain: Sequence[BeaconBlockHeader],
    attesting_set: AttestingSetSummary,
    core_members: CoreMembers,
    attestations: Sequence[SingleAttestation],
) -> LightClientHeadConfirmation:
    """
    Return the confirmation of ``attested_header`` by the core votes in
    ``attestations``, all of one slot, that name the last block of
    ``head_chain`` or, when it is empty, ``attested_header``.
    """
    position_of = {member.validator_index: position for position, member in enumerate(core_members)}
    groups: dict[AttestationData, dict[int, XMSSSignature]] = {}
    for attestation in attestations:
        if attestation.attester_index not in position_of:
            continue
        position = position_of[attestation.attester_index]
        if core_members[position].slashed:
            continue
        groups.setdefault(attestation.data, {})[position] = attestation.signature

    compact = []
    for data, votes in groups.items():
        positions = sorted(votes)
        participation = CoreParticipation(
            data=[position in votes for position in range(len(core_members))]
        )
        compact.append(
            CompactCoreAttestation(
                data=data,
                participation=participation,
                signatures=XMSSSignatures(data=[votes[position] for position in positions]),
            )
        )

    return LightClientHeadConfirmation(
        attested_header=attested_header,
        head_chain=HeadChain(data=list(head_chain)),
        core_root=attesting_set.core_root,
        attestations=CoreAttestations(data=compact),
    )
```

### `create_core_delta`

```python
def create_core_delta(previous: CoreMembers, next: CoreMembers) -> CoreDelta:
    """
    Return the delta that ``apply_core_delta`` turns ``previous`` into
    ``next`` with.
    """
    before = {member.validator_index: member for member in previous}
    after = {member.validator_index: member for member in next}
    return CoreDelta(
        base_root=hash_tree_root(previous),
        removed=AttestingSetIndices(data=sorted(index for index in before if index not in after)),
        upserted=CoreMembers(
            data=[
                after[index]
                for index in sorted(after)
                if index not in before or before[index] != after[index]
            ]
        ),
    )
```

### `create_empty_head_confirmation`

*Note*: For a set update from a header the light client already holds, such as
its bootstrap header, the node passes a confirmation without attestations;
`process_core_update` accepts it only for a header the store accepted before.

```python
def create_empty_head_confirmation(
    attested_header: LightClientCoreHeader, attesting_set: AttestingSetSummary
) -> LightClientHeadConfirmation:
    """
    Return a confirmation of ``attested_header`` under ``attesting_set`` that
    carries no votes.
    """
    return LightClientHeadConfirmation(
        attested_header=attested_header,
        head_chain=HeadChain(),
        core_root=attesting_set.core_root,
        attestations=CoreAttestations(),
    )
```

### `create_finality`

```python
def create_finality(
    state: BeaconState, finalized_block: SignedBeaconBlock | None
) -> tuple[LightClientCoreHeader, FinalizedRootBranch]:
    """
    Return the header of ``finalized_block`` and the branch that proves it as
    the finalized checkpoint recorded in ``state``, both empty for ``None``.
    """
    if finalized_block is None:
        return LightClientCoreHeader.empty(), FinalizedRootBranch()
    finalized_header = LightClientCoreHeader.empty()
    if state.finalized_checkpoint.root != Bytes32():
        finalized_header = block_to_light_client_core_header(finalized_block)
        assert hash_tree_root(finalized_header.beacon) == state.finalized_checkpoint.root
    else:
        assert finalized_block.message.slot == GENESIS_SLOT
    return finalized_header, FinalizedRootBranch(
        data=compute_merkle_proof(state, FINALIZED_ROOT_GINDEX_IZAR)
    )
```

### `create_light_client_core_update`

```python
def create_light_client_core_update(
    state: BeaconState,
    block: SignedBeaconBlock,
    confirmation: LightClientHeadConfirmation,
    core_members: CoreMembers,
    next_core_members: CoreMembers,
    finalized_block: SignedBeaconBlock | None,
) -> LightClientCoreUpdate:
    """
    Return the set update from the epoch of ``block``, whose post-state is
    ``state`` and whose confirmation under the core of that epoch is
    ``confirmation``, to the next epoch. ``core_members`` are the members of
    the block's epoch and ``next_core_members`` those of the next. For a block
    the light client already holds, ``confirmation`` MAY carry no votes.
    ``finalized_block`` is the block of ``state.finalized_checkpoint``, or the
    genesis block while that checkpoint still has the zero root; ``None``
    leaves finality out of the update.
    """
    epoch = compute_epoch_at_slot(block.message.slot)
    next_epoch = Epoch(epoch + 1)
    attesting_set = get_attesting_set(state, next_epoch)
    assert hash_tree_root(core_members) == get_attesting_set(state, epoch).core_root
    assert hash_tree_root(next_core_members) == attesting_set.core_root
    assert confirmation.attested_header == block_to_light_client_core_header(block)

    finalized_header, finality_branch = create_finality(state, finalized_block)

    return LightClientCoreUpdate(
        confirmation=confirmation,
        attesting_set=create_attesting_set_summary(attesting_set),
        attesting_set_branch=AttestingSetBranch(
            data=compute_merkle_proof(state, get_attesting_set_gindex(next_epoch))
        ),
        randao_mix=get_randao_mix_for_epoch(state, next_epoch),
        randao_mix_branch=RandaoMixBranch(
            data=compute_merkle_proof(state, get_randao_mix_gindex(next_epoch))
        ),
        delta=create_core_delta(core_members, next_core_members),
        finalized_header=finalized_header,
        finality_branch=finality_branch,
    )
```

### `create_core_vote_certificate`

*Note*: The blocks of the target epoch and of the next carry the attestations
with one XMSS signature per attester, so a node can build a certificate from
blocks alone. The entries depend on `core_members`, the core that the light
client holds, but the hash tree roots of the signatures do not, so a node that
caches them builds a certificate for another stored core with a few hashes per
member.

```python
def create_core_vote_certificate(
    core_members: CoreMembers, target: Checkpoint, attestations: Sequence[SingleAttestation]
) -> CoreVoteCertificate:
    """
    Return the certificate that the members in ``core_members`` whose votes are
    in ``attestations`` voted for ``target``.
    """
    votes = {
        attestation.attester_index: attestation
        for attestation in attestations
        if attestation.data.target == target
    }
    entries = []
    starts = []
    positions = []
    signed_weight = Gwei(0)
    for position, member in enumerate(core_members):
        if member.slashed or member.validator_index not in votes:
            entries.append(CertificateEntry.empty())
            continue
        entries.append(
            CertificateEntry(
                signature=votes[member.validator_index].signature, weight_before=signed_weight
            )
        )
        starts.append(signed_weight)
        positions.append(position)
        signed_weight += member.effective_balance

    committed_entries = CertificateEntries(data=entries)
    statement = CertificateStatement(
        core_root=hash_tree_root(core_members),
        target=target,
        entries_root=hash_tree_root(committed_entries),
        signed_weight=signed_weight,
    )
    core_weight = Gwei(sum(member.effective_balance for member in core_members))
    coin_count = Uint64(1)
    while not is_sufficient_coin_count(signed_weight, core_weight, coin_count):
        coin_count += Uint64(1)
        assert coin_count <= MAX_CERTIFICATE_COINS

    # The position whose range each coin falls into
    seed = hash_tree_root(statement)
    selected = set()
    for index in range(coin_count):
        coin = compute_certificate_coin(seed, Uint64(index), signed_weight)
        selected.add(positions[len([start for start in starts if start <= coin]) - 1])

    vote_data: list[AttestationData] = []
    reveals = []
    for position in sorted(selected):
        data = votes[core_members[position].validator_index].data
        if data not in vote_data:
            vote_data.append(data)
        gindex = GeneralizedIndex(CERTIFICATE_ENTRY_GINDEX + position)
        reveals.append(
            CertificateReveal(
                position=Uint64(position),
                data_index=Uint64(vote_data.index(data)),
                entry=entries[position],
                branch=CertificateEntryBranch(data=compute_merkle_proof(committed_entries, gindex)),
            )
        )
    return CoreVoteCertificate(
        statement=statement,
        coin_count=coin_count,
        vote_data=CertificateVoteData(data=vote_data),
        reveals=CertificateReveals(data=reveals),
    )
```

### `create_light_client_core_skip`

```python
def create_light_client_core_skip(
    state: BeaconState,
    block: SignedBeaconBlock,
    certificate: CoreVoteCertificate,
    stored_core_members: CoreMembers,
    core_members: CoreMembers,
    finalized_block: SignedBeaconBlock | None,
) -> LightClientCoreSkip:
    """
    Return the skip from ``stored_core_members``, the core a light client holds,
    to the epoch of the target of ``certificate``. ``block``, whose post-state
    is ``state``, is the block of that checkpoint, ``core_members`` are the
    members of its epoch, and ``finalized_block`` is as in
    ``create_light_client_core_update``.
    """
    target = certificate.statement.target
    attesting_set = get_attesting_set(state, target.epoch)
    assert certificate.statement.core_root == hash_tree_root(stored_core_members)
    assert hash_tree_root(core_members) == attesting_set.core_root
    assert hash_tree_root(block.message) == target.root
    finalized_header, finality_branch = create_finality(state, finalized_block)

    return LightClientCoreSkip(
        attested_header=block_to_light_client_core_header(block),
        certificate=certificate,
        attesting_set=create_attesting_set_summary(attesting_set),
        attesting_set_branch=AttestingSetBranch(
            data=compute_merkle_proof(state, get_attesting_set_gindex(target.epoch))
        ),
        randao_mix=get_randao_mix_for_epoch(state, target.epoch),
        randao_mix_branch=RandaoMixBranch(
            data=compute_merkle_proof(state, get_randao_mix_gindex(target.epoch))
        ),
        delta=create_core_delta(stored_core_members, core_members),
        finalized_header=finalized_header,
        finality_branch=finality_branch,
    )
```
