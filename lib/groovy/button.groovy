// mc-ai-e2e run <run> button label='Text' [index=0]
// Click a widget of the open screen by its label (plain text, exact, else the first one that
// contains it): a real left press and release at the widget's centre through the screen.
def MBE = java.type('net.minecraft.client.input.MouseButtonEvent')
def MBI = java.type('net.minecraft.client.input.MouseButtonInfo')
def info = sync { mc.screen == null ? null : [cls: shortName(mc.screen), widgets: widgets(mc.screen)] }
if (info == null) return J([error: 'no screen open'])
def cands = info.widgets.findAll { it.text == P.label && it.x != null }
if (!cands) cands = info.widgets.findAll { it.text?.contains(P.label.toString()) && it.x != null }
if (!cands) return J([error: "no widget labelled ${P.label} on ${info.cls}; have: " + info.widgets.findAll { it.text }.collect { it.text }.join(', ')])
def w = cands[(P.index ?: 0) as int]
sync {
  def ev = MBE((w.x + w.w / 2) as double, (w.y + w.h / 2) as double, MBI(0, 0))
  mc.screen.mouseClicked(ev, false)
  if (mc.screen != null) mc.screen.mouseReleased(ev)
}
Thread.sleep(150)
return J([clicked: w, screen: sync { mc.screen == null ? null : [cls: shortName(mc.screen), title: plain(mc.screen.getTitle())] }])
