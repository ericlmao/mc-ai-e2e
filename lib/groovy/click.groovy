// mc-ai-e2e click / drag: P.clicks = [[slot, button, 'CLICK_TYPE'], ...] sent through the real client
// path (MultiPlayerGameMode.handleInventoryMouseClick), then wait for the server's answer to settle.
def CT = java.type('net.minecraft.world.inventory.ClickType')
def before = sync { screenInfo(false, false) }
if (!before.open) return J([error: 'no screen open'])
if (!before.container) return J([error: "screen ${before.cls} is not a container"])
def size = sync { java.list(mc.screen.getMenu().slots).size() }
def bad = P.clicks.find { c -> (c[0] as int) != -999 && ((c[0] as int) < 0 || (c[0] as int) >= size) }
if (bad) return J([error: "slot ${bad[0]} is outside this menu (0-${size - 1}: ${before.size} menu slots, then the player inventory); the offhand has no slot here, use --offhand to swap a slot with it"])
// P.guard (a click by item): send only while that menu is open and that slot holds that stack.
def g = P.guard
def sent = sync {
  def menu = mc.screen.getMenu()
  if (menu.containerId != before.containerId) return false
  if (g != null) {
    if (menu.containerId != (g.containerId as int)) return 'the menu changed before the click was sent'
    def now = itemInfo(java.list(menu.slots)[g.slot as int].getItem(), false)
    def want = g.item
    if (now == null || now.id != want.id || now.count != (want.count as int) || now.name != want.name
        || (now.lore ?: []) != (want.lore ?: [])) return "slot ${g.slot} changed before the click was sent"
  }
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
