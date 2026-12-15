#include <cassert>
#include "MatcSourceList.h"
#include "MatcChoice.h"

static int sends;
bool countForward(const matc::Track &) { ++sends; return true; }

struct MemoryState {
    matc::Choice bytes{};
    matc::Record status = matc::Record::Empty;
    unsigned writes = 0, erases = 0;
    bool writable = true;
};
struct Storage {
    MemoryState &state;
    matc::Record read(matc::Choice &value) {
        if (state.status == matc::Record::Data) value = state.bytes;
        return state.status;
    }
    bool write(const matc::Choice &value) {
        ++state.writes;
        if (!state.writable) return false;
        state.bytes = value;
        state.status = matc::Record::Data;
        return true;
    }
    bool erase() {
        ++state.erases;
        state.status = matc::Record::Empty;
        return true;
    }
};
static void testRememberedChoices()
{
    using Choice = matc::ChoiceMemory<Storage>;
    const uint8_t a[] = {2, 0, 0, 0, 0, 1}, b[] = {2, 0, 0, 0, 0, 2};
    MemoryState data;
    Choice first(matc::Role::Playback, {data});
    assert(first.load(a) && first.current.enabled == 0 && data.writes == 0);
    assert(!first.set(a, 0, true));    // No automatic first-row selection.
    assert(first.set(a, 42, true));
    assert(first.set(a, 42, true) && data.writes == 1);
    Choice reboot(matc::Role::Playback, {data});
    assert(reboot.load(a) && reboot.current.source == 42 && reboot.current.enabled);
    matc::Playback player;
    player.choose(reboot.current.source, reboot.current.enabled);
    assert(!player.canOutput(true, 7, true, true));     // Different first-arriving row.
    assert(!player.canOutput(true, 42, false, true));   // Selected row arrived stale.
    assert(!player.canOutput(false, 42, true, true));   // Peer unavailable.
    assert(player.canOutput(true, 42, true, true));     // Exact ID, present peer and fresh.
    assert(player.canOutput(true, 42, false, true));
    assert(!player.canOutput(false, 42, false, true));  // Presence lost. No stale resume.
    assert(!player.canOutput(true, 42, false, true));
    assert(player.canOutput(true, 42, true, true));
    assert(!player.canOutput(true, 42, false, false));  // Selected row expired.
    assert(!player.canOutput(true, 7, true, true));
    assert(data.writes == 1);
    assert(reboot.set(a, 42, false));
    Choice stopped(matc::Role::Playback, {data});
    assert(stopped.load(a) && stopped.current.source == 42 && !stopped.current.enabled);
    player.choose(stopped.current.source, stopped.current.enabled);
    assert(!player.canOutput(true, 42, true, true));
    assert(stopped.set(a, 42, true));
    assert(stopped.load(b) && !stopped.current.enabled && stopped.current.source == 0);
    assert(stopped.load(a) && !stopped.current.enabled && data.erases == 1);
    assert(stopped.set(a, 91, true));
    data.writable = false;
    assert(!stopped.set(a, 91, false) && !stopped.current.enabled);
    assert(stopped.load(a) && !stopped.current.enabled);

    MemoryState maxData;
    Choice forwarding(matc::Role::Forward, {maxData});
    assert(forwarding.load(a) && !forwarding.current.enabled && maxData.writes == 0);
    assert(!forwarding.set(a, 42, true));
    assert(forwarding.set(a, 0, true));
    Choice maxReboot(matc::Role::Forward, {maxData});
    assert(maxReboot.loadSaved() && matc::samePeer(maxReboot.current.peer, a));
    assert(maxReboot.current.enabled && maxData.erases == 0);
    assert(maxReboot.load(a) && maxReboot.current.enabled);
    assert(maxReboot.set(a, 0, false) && maxReboot.set(a, 0, false) && maxData.writes == 2);
    assert(maxReboot.load(a) && !maxReboot.current.enabled);
    assert(maxReboot.loadSaved() && matc::samePeer(maxReboot.current.peer, a));
    assert(!maxReboot.current.enabled && maxData.erases == 0);
    maxData.status = matc::Record::Invalid;
    assert(!maxReboot.loadSaved() && !matc::usablePeer(maxReboot.current.peer));
    assert(maxData.erases == 0);
    assert(!maxReboot.load(a) && !maxReboot.current.enabled);
}

int main()
{
    testRememberedChoices();
    matc::SourceList list;
    matc::Track item{};
    item.version = 1;
    item.id = 4;
    item.remainingMs = 3000;
    item.length = 1;
    item.label[0] = 'X';
    list.setStreaming(true);
    assert(list.receive(item, 1000, countForward));
    assert(sends == 1);
    item.remainingMs = 1500;
    assert(list.receive(item, 2500, countForward));
    assert(list.ageMs(0, 2500) == 1500);
    list.expire(4000);
    assert(list.count() == 1 && list.freshCount(4000) == 0);
    list.expire(90999);
    assert(list.count() == 1 && list.ageMs(0, 90999) == 89999);
    list.expire(91000);
    assert(list.count() == 0 && sends == 2);

    item.remainingMs = 3000;
    assert(list.receive(item, 100000, countForward));
    list.expire(161000);
    assert(list.count() == 1 && list.freshCount(161000) == 0);
    assert(list.receive(item, 161000, countForward));
    assert(list.count() == 1 && list.ageMs(0, 161000) == 0);
    assert(list.freshCount(161000) == 1 && sends == 4);
}
