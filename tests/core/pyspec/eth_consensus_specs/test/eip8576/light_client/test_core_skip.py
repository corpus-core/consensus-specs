from eth_consensus_specs.test.context import (
    expect_assertion_error,
    fork_epochs_at_genesis,
    spec_configured_state_test,
    with_eip8576_and_later,
)
from eth_consensus_specs.test.eip8576.light_client.test_core_sync import (
    apply_block,
    bootstrap_store,
    confirm_block,
    core_members_of,
)
from eth_consensus_specs.test.helpers.constants import IZAR
from eth_consensus_specs.test.helpers.izar.attestations import get_single_attestations_at_slot
from eth_consensus_specs.test.helpers.state import next_epoch, next_slot


def setup_skip(spec, state, epochs=3):
    """
    A store in the current epoch, then the checkpoint block ``epochs`` later,
    in the first slot of its epoch, with its post-state and the target votes of
    every core member on duty in that epoch.
    """
    next_epoch(spec, state)
    store = bootstrap_store(spec, state, apply_block(spec, state))
    for _ in range(epochs - 1):
        next_epoch(spec, state)
    while (state.slot + 1) % spec.SLOTS_PER_EPOCH != 0:
        next_slot(spec, state)
    signed_block = apply_block(spec, state)
    block_state = state.copy()
    epoch = spec.get_current_epoch(state)
    target = spec.Checkpoint(epoch=epoch, root=spec.hash_tree_root(signed_block.message))
    votes = []
    for _ in range(spec.SLOTS_PER_EPOCH):
        votes += get_single_attestations_at_slot(spec, state, state.slot)
        next_slot(spec, state)
    assert all(vote.data.target == target for vote in votes)
    return store, block_state, signed_block, target, votes


def make_skip(spec, store, block_state, signed_block, target, votes):
    certificate = spec.create_core_vote_certificate(store.core_members, target, votes)
    return spec.create_light_client_core_skip(
        block_state,
        signed_block,
        certificate,
        store.core_members,
        core_members_of(spec, block_state, target.epoch),
        None,
    )


def is_valid(spec, state, store, certificate):
    return spec.is_valid_core_vote_certificate(
        certificate, store.core_members, state.genesis_validators_root
    )


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_core_skip(spec, state):
    """
    One skip leads over several epochs to the committed set of the target
    epoch. The store then moves on as usual: it confirms a head of that epoch,
    and a set update that names the checkpoint block needs no votes.
    """
    store, block_state, signed_block, target, votes = setup_skip(spec, state)
    assert target.epoch == store.attesting_set.epoch + 3
    skip = make_skip(spec, store, block_state, signed_block, target, votes)

    spec.process_core_skip(store, skip, None, state.slot, state.genesis_validators_root)

    assert store.attesting_set == spec.create_attesting_set_summary(
        spec.get_attesting_set(block_state, target.epoch)
    )
    assert spec.hash_tree_root(store.core_members) == store.attesting_set.core_root
    assert store.seed == spec.get_seed(block_state, target.epoch, spec.DOMAIN_BEACON_ATTESTER)
    assert store.header == store.head == spec.block_to_light_client_core_header(signed_block)
    yield "skip", skip

    head_state = block_state.copy()
    head_block = apply_block(spec, head_state)
    confirmation = confirm_block(spec, head_state, store, head_block)
    spec.process_head_confirmation(store, confirmation, state.slot, state.genesis_validators_root)
    assert store.head == spec.block_to_light_client_core_header(head_block)

    update = spec.create_light_client_core_update(
        block_state,
        signed_block,
        spec.create_empty_head_confirmation(store.header, store.attesting_set),
        store.core_members,
        core_members_of(spec, block_state, target.epoch + 1),
        None,
    )
    spec.process_core_update(store, update, state.slot, state.genesis_validators_root)
    assert store.attesting_set.epoch == target.epoch + 1


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_core_skip_after_core_change(spec, state):
    """
    The core may change on the way: votes are weighed with the stored core, and
    the delta leads to the members of the target epoch.
    """
    next_epoch(spec, state)
    store = bootstrap_store(spec, state, apply_block(spec, state))
    # A stored member exits, so the next set update drops it from the core
    leaving = store.core_members[0].validator_index
    state.validators[leaving].exit_epoch = spec.get_current_epoch(state) + 1
    state.validators[leaving].withdrawable_epoch = spec.get_current_epoch(state) + 300
    for _ in range(3):
        next_epoch(spec, state)
    while (state.slot + 1) % spec.SLOTS_PER_EPOCH != 0:
        next_slot(spec, state)
    signed_block = apply_block(spec, state)
    block_state = state.copy()
    epoch = spec.get_current_epoch(state)
    target = spec.Checkpoint(epoch=epoch, root=spec.hash_tree_root(signed_block.message))
    votes = []
    for _ in range(spec.SLOTS_PER_EPOCH):
        votes += get_single_attestations_at_slot(spec, state, state.slot)
        next_slot(spec, state)

    skip = make_skip(spec, store, block_state, signed_block, target, votes)
    assert leaving in skip.delta.removed
    spec.process_core_skip(store, skip, None, state.slot, state.genesis_validators_root)
    assert leaving not in [member.validator_index for member in store.core_members]
    yield "skip", skip


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_core_skip_trusted_checkpoint(spec, state):
    """
    With a trusted checkpoint the skip must name it, and the certificate is
    checked all the same.
    """
    store, block_state, signed_block, target, votes = setup_skip(spec, state)
    skip = make_skip(spec, store, block_state, signed_block, target, votes)

    def process(store, skip, trusted_checkpoint):
        spec.process_core_skip(
            store, skip, trusted_checkpoint, state.slot, state.genesis_validators_root
        )

    other = spec.Checkpoint(epoch=target.epoch, root=spec.Root(b"\x42" * 32))
    expect_assertion_error(lambda: process(store, skip, other))

    # A trusted checkpoint does not replace the votes
    forged = skip.copy()
    forged.certificate.reveals.pop()
    expect_assertion_error(lambda: process(store, forged, target))

    process(store, skip, target)
    assert store.attesting_set.epoch == target.epoch
    yield "skip", skip


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_core_skip_rejects_mismatch(spec, state):
    """
    A skip is rejected if its header is not the target, if it leads back or to
    a slot in the future, if its set is another one, or if the delta starts
    from another core.
    """
    store, block_state, signed_block, target, votes = setup_skip(spec, state)
    skip = make_skip(spec, store, block_state, signed_block, target, votes)

    def rejects(skip, slot=state.slot):
        expect_assertion_error(
            lambda: spec.process_core_skip(store, skip, None, slot, state.genesis_validators_root)
        )

    rejects(skip, slot=signed_block.message.slot - 1)
    bad = skip.copy()
    bad.attested_header = store.header
    rejects(bad)
    bad = skip.copy()
    bad.attesting_set.orbit_candidate_count += 1
    rejects(bad)
    bad = skip.copy()
    bad.randao_mix = spec.Bytes32(b"\x42" * 32)
    rejects(bad)
    bad = skip.copy()
    bad.delta.base_root = spec.Root(b"\x42" * 32)
    rejects(bad)
    bad = skip.copy()
    bad.finalized_header = store.header
    rejects(bad)

    spec.process_core_skip(store, skip, None, state.slot, state.genesis_validators_root)
    rejects(skip)
    yield "skip", skip


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_certificate_needs_two_thirds(spec, state):
    """
    No certificate exists for votes of two thirds of the core weight or less.
    A prover that claims more weight than signed cannot answer its coins.
    """
    store, _, _, target, votes = setup_skip(spec, state)
    core = [member.validator_index for member in store.core_members]
    signers = set(core[: len(core) * 6 // 10])
    some_votes = [vote for vote in votes if vote.attester_index in signers]
    expect_assertion_error(
        lambda: spec.create_core_vote_certificate(store.core_members, target, some_votes)
    )

    # Claim the votes of the others with signatures that are not theirs
    signature = some_votes[0].signature
    claimed = []
    for vote in votes:
        vote = vote.copy()
        if vote.attester_index not in signers:
            vote.signature = signature
        claimed.append(vote)
    certificate = spec.create_core_vote_certificate(store.core_members, target, claimed)
    assert not is_valid(spec, state, store, certificate)

    # Leaving the forged entries out leaves coins without an answer
    certificate.reveals = spec.CertificateReveals(
        data=[
            reveal
            for reveal in certificate.reveals
            if store.core_members[reveal.position].validator_index in signers
        ]
    )
    assert not is_valid(spec, state, store, certificate)
    yield "certificate", certificate


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_certificate_rejects_tampering(spec, state):
    """
    The coins depend on the commitment, so no part of a certificate can change
    after it.
    """
    store, _, _, target, votes = setup_skip(spec, state)
    certificate = spec.create_core_vote_certificate(store.core_members, target, votes)
    assert is_valid(spec, state, store, certificate)
    assert len(certificate.reveals) <= certificate.coin_count

    def tampered(change):
        bad = certificate.copy()
        change(bad)
        return bad

    def fewer_coins(bad):
        bad.coin_count -= 1

    def less_weight(bad):
        bad.statement.signed_weight -= spec.EFFECTIVE_BALANCE_INCREMENT

    def more_weight(bad):
        bad.statement.signed_weight += spec.EFFECTIVE_BALANCE_INCREMENT

    def no_weight(bad):
        bad.statement.signed_weight = 0

    def other_target(bad):
        bad.statement.target.root = spec.Root(b"\x42" * 32)

    def other_core(bad):
        bad.statement.core_root = spec.Root(b"\x42" * 32)

    def other_range(bad):
        bad.reveals[0].entry.weight_before += 1

    def other_position(bad):
        bad.reveals[0].position = bad.reveals[1].position

    def position_out_of_bounds(bad):
        bad.reveals[0].position = len(store.core_members)

    def missing_data(bad):
        bad.reveals[0].data_index = len(bad.vote_data)

    def too_many_coins(bad):
        bad.coin_count = spec.MAX_CERTIFICATE_COINS + 1

    for change in (
        fewer_coins,
        less_weight,
        more_weight,
        no_weight,
        other_target,
        other_core,
        other_range,
        other_position,
        position_out_of_bounds,
        missing_data,
        too_many_coins,
    ):
        assert not is_valid(spec, state, store, tampered(change)), change.__name__
    yield "certificate", certificate


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_certificate_ignores_slashed_votes(spec, state):
    """
    A slashed member counts in the core weight, but its vote is neither
    committed nor accepted.
    """
    store, _, _, target, votes = setup_skip(spec, state)
    before = spec.create_core_vote_certificate(store.core_members, target, votes)
    position = before.reveals[0].position
    member = store.core_members[position].copy()
    member.slashed = True
    store.core_members[position] = member
    store.attesting_set.core_root = spec.hash_tree_root(store.core_members)

    certificate = spec.create_core_vote_certificate(store.core_members, target, votes)
    assert is_valid(spec, state, store, certificate)
    assert position not in [reveal.position for reveal in certificate.reveals]
    assert (
        certificate.statement.signed_weight
        == before.statement.signed_weight - member.effective_balance
    )

    # The same votes with the slashed member among them
    before.statement.core_root = store.attesting_set.core_root
    assert not is_valid(spec, state, store, before)
    yield "certificate", certificate


@with_eip8576_and_later
@spec_configured_state_test(fork_epochs_at_genesis(IZAR))
def test_core_skip_beyond_limit(spec, state):
    """
    Without a trusted checkpoint a skip covers at most ``MAX_CORE_SKIP_EPOCHS``
    epochs, with one it may be longer.
    """
    epochs = int(spec.MAX_CORE_SKIP_EPOCHS) + 1
    store, block_state, signed_block, target, votes = setup_skip(spec, state, epochs)
    assert target.epoch == store.attesting_set.epoch + epochs
    skip = make_skip(spec, store, block_state, signed_block, target, votes)

    expect_assertion_error(
        lambda: spec.process_core_skip(store, skip, None, state.slot, state.genesis_validators_root)
    )
    spec.process_core_skip(store, skip, target, state.slot, state.genesis_validators_root)
    assert store.attesting_set.epoch == target.epoch
    yield "skip", skip
