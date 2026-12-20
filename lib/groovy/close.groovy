// mc-ai-e2e close: close the open screen the way Escape does (Screen.onClose; a container screen's
// onClose sends the close packet through player.closeContainer()), then confirm it is gone.
def before = sync { def s = mc.screen; s == null ? null : [cls: shortName(s), title: plain(s.getTitle())] }
if (before == null) return J([error: 'no screen open'])
sync { mc.screen.onClose() }
def t0 = System.currentTimeMillis(), now = null
while (System.currentTimeMillis() - t0 < 1000) {
  now = sync { def s = mc.screen; s == null ? null : [cls: shortName(s), title: plain(s.getTitle())] }
  if (now != before) break
  Thread.sleep(50)
}
return J([before: before, after: now])
