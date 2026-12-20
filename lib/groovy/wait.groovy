// mc-ai-e2e run <run> wait [title='X'] [chat='Y'] [screen=closed|open] [timeoutMs=10000]
// Poll every 100 ms, inside one call, until every given condition holds: the open screen's
// title equals X, a chat line added after the call started contains Y, a screen is open or
// closed. mc-ai-e2e run raises the mc_execute deadline to timeoutMs + 5 s. Exit 1 on timeout.
def limit = (P.timeoutMs ?: 10000) as long
def base = sync { def m = java.list(mc.gui.getChat().allMessages); m ? [t: m[0].addedTime(), s: plain(m[0].content())] : null }
def t0 = System.currentTimeMillis(), state = null
while (true) {
  state = sync {
    def s = mc.screen, lines = []
    for (m in java.list(mc.gui.getChat().allMessages)) { if (base != null && m.addedTime() <= base.t && (m.addedTime() < base.t || plain(m.content()) == base.s)) break; lines << plain(m.content()) }
    [title: s == null ? null : plain(s.getTitle()), open: s != null, lines: lines]
  }
  def ok = (P.title == null || state.title == P.title) && (P.chat == null || state.lines.any { it.contains(P.chat.toString()) }) &&
           (P.screen == null || state.open == (P.screen == 'open'))
  if (ok) return J([ok: true, ms: System.currentTimeMillis() - t0, title: state.title])
  if (System.currentTimeMillis() - t0 > limit) break
  Thread.sleep(100)
}
return J([ok: false, error: "timed out after ${limit} ms", title: state.title, chat: state.lines.reverse().take(5)])
