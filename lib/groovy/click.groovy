// mc-ai-e2e click / drag: P.clicks = [[slot, button, 'CLICK_TYPE'], ...] sent through the real client
// path (MultiPlayerGameMode.handleInventoryMouseClick), then wait for the server's answer to settle.
def CT = java.type('net.minecraft.world.inventory.ClickType')
// P.guard (a click by item, taken when it was selected): send only while that very menu is open
// unchanged (window, title, state id, menu size) and the slot, one of the menu's own (not the
// player inventory's), holds that stack; else answer stale, unsent.
def g = P.guard
def CHANGED = 'the menu changed before the click was sent'
def before = sync { screenInfo(false, false) }
if (g != null && !before.container) return J([stale: 'the menu closed before the click was sent'])
if (!before.open) return J([error: 'no screen open'])
if (!before.container) return J([error: "screen ${before.cls} is not a container"])
def size = sync { def s = mc.screen; (g != null && !isContainer(s)) ? 0 : java.list(s.getMenu().slots).size() }
def bad = P.clicks.find { c -> (c[0] as int) != -999 && ((c[0] as int) < 0 || (c[0] as int) >= size) }
if (bad && g != null) return J([stale: CHANGED])
if (bad) return J([error: "slot ${bad[0]} is outside this menu (0-${size - 1}: ${before.size} menu slots, then the player inventory); the offhand has no slot here, use --offhand to swap a slot with it"])
def sent = sync {
  if (g != null) {
    def s = mc.screen
    if (!isContainer(s)) return 'the menu closed before the click was sent'
    def m = s.getMenu(), slots = java.list(m.slots), i = g.slot as int
    def own = { sl -> java.typeName(sl.container) != 'net.minecraft.world.entity.player.Inventory' }
    if (m.containerId != (g.containerId as int) || m.containerId != before.containerId || plain(s.getTitle()) != g.title
        || g.revision == null || m.getStateId() != (g.revision as int) || g.size == null
        || slots.count { own(it) } != (g.size as int) || i < 0 || i >= (g.size as int) || i >= slots.size()
        || !own(slots[i])) return CHANGED
    def now = itemInfo(slots[i].getItem(), false), want = g.item
    if (now == null || now.id != want.id || now.count != (want.count as int) || now.name != want.name
        || (now.lore ?: []) != (want.lore ?: [])) return "slot ${g.slot} changed before the click was sent"
  }
  def menu = mc.screen.getMenu()
  if (menu.containerId != before.containerId) return false
  P.clicks.each { c -> mc.gameMode.handleInventoryMouseClick(menu.containerId, c[0] as int, c[1] as int, CT.valueOf(c[2]), player) }
  true
}
if (sent instanceof CharSequence) return J([stale: sent.toString()])
if (!sent) return J([error: 'the screen changed before the click was sent'])
// Settle: at least 200 ms (a server round trip), then 150 ms without change, at most P.maxMs.
def t0 = System.currentTimeMillis(), last = t0, prev = null, after = null
while (true) {
  Thread.sleep(50)
  after = sync { screenInfo(false, false) }
  def sig = J(after), now = System.currentTimeMillis()
  if (sig != prev) { prev = sig; last = now }
  if ((now - t0 >= 200 && now - last >= 150) || now - t0 >= (P.maxMs ?: 1000)) break
}
return J([before: before, after: after, settledMs: last - t0])
