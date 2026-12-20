// mc-ai-e2e run <run> hover slot=<menu slot index>
// Move the real pointer over a slot of the open container (MouseHandler.onMove, window pixels:
// GUI coordinates times the GUI scale) so its tooltip renders in the next screenshot.
def r = sync {
  def s = mc.screen
  if (s == null) return null
  def slot = s.getMenu().slots.get(P.slot as int), scale = mc.getWindow().getGuiScale()
  def x = (s.leftPos + slot.x + 8) * scale, y = (s.topPos + slot.y + 8) * scale
  mc.mouseHandler.onMove(mc.getWindow().handle(), x, y)
  [x: x, y: y, item: itemInfo(slot.getItem(), false)]
}
if (r == null) return J([error: 'no screen open'])
Thread.sleep(150)
return J(r)
