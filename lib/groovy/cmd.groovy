// mc-ai-e2e cmd, in one bridge request: this script with P.phase 'base' (remember the newest chat
// line, action bar and title in the persistent binding), mc_run_command, then P.phase 'poll':
// collect the chat lines added since, until P.waitMs, or 300 ms of quiet after the first line.
def hudNow = { def g = mc.gui
  [ab: plain(g.overlayMessageString), abT: g.overlayMessageTime, t: plain(g.title), st: plain(g.subtitle), tT: g.titleTime] }
def chatNow = { java.list(mc.gui.getChat().allMessages) }
def screenNow = { def s = mc.screen
  if (s == null) return null
  def m = [cls: shortName(s), title: plain(s.getTitle())]
  if (isContainer(s)) {
    def menu = s.getMenu()
    m.containerId = menu.containerId
    try { m.menuType = BI.MENU.getKey(menu.getType()).toString() } catch (ignored) { m.menuType = shortName(menu) }
  }
  m }
if (P.phase == 'base') {
  ogeCmdBase = sync { def m = chatNow(); [chat: m ? [t: m[0].addedTime(), s: plain(m[0].content())] : null, hud: hudNow(), screen: screenNow(), at: System.currentTimeMillis()] }
  if (P.say != null) sync { player.connection.sendChat(P.say as String) }  // mc-ai-e2e say: plain chat
  return J([ok: true])
}
def base = ogeCmdBase
def fresh = {
  def out = []
  for (m in chatNow()) {
    if (base.chat != null && m.addedTime() == base.chat.t && plain(m.content()) == base.chat.s) break
    if (base.chat != null && m.addedTime() < base.chat.t) break
    out << m
  }
  out.reverse()
}
// P.waitScreenMs (cmd --wait-screen): wait for a menu to open instead, then for 300 ms of quiet.
def t0 = base.at, firstAt = null, n = 0, lines = null, screenAt = null
def waitScreen = (P.waitScreenMs ?: 0) as long
while (true) {
  def now = System.currentTimeMillis()
  def got = sync { fresh().size() }
  if (got != n) { n = got; firstAt = now }
  if (waitScreen && screenAt == null) { def s = sync { screenNow() }; if (s?.containerId != null && s != base.screen) screenAt = now }
  def quiet = firstAt != null && now - firstAt >= 300
  if (waitScreen) {
    if (screenAt != null && now - screenAt >= 300 && (firstAt == null || quiet)) break
    if (now - t0 >= waitScreen) break
  } else if (now - t0 >= (P.waitMs as long) || quiet) break
  Thread.sleep(50)
}
return J(sync {
  def h = hudNow(), b = base.hud, scr = screenNow()
  [lines: fresh().collect { m -> P.json ? [text: plain(m.content()), json: compJson(m.content())] : plain(m.content()) },
   actionbar: (h.ab != b.ab || h.abT > b.abT) && h.abT > 0 ? h.ab : null,
   title: (h.t != b.t || h.st != b.st || h.tT > b.tT) && h.tT > 0 ? [title: h.t, subtitle: h.st] : null,
   screen: scr != base.screen ? (scr ?: [closed: true]) : null,
   ms: System.currentTimeMillis() - t0,
   mark: base.chat ? [addedTime: base.chat.t, plain: base.chat.s] : [addedTime: -1, plain: null]]
})
