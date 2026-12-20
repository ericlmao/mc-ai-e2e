// mc-ai-e2e run <run> key name=<mapping> [hold=ms]
// Press a key binding as the keyboard would. name: a field of mc.options without the "key"
// prefix (swapOffhand, drop, jump, shift, up, down, left, right, inventory, chat, ...). Without
// hold it is one click (KeyMapping.click, consumed on the next tick when no screen is open);
// with hold=<ms> the key is held down that long (movement keys, sneak, jump, attack, use).
def KM = java.type('net.minecraft.client.KeyMapping')
def km = sync { mc.options."key${P.name.capitalize()}" }
if (km == null) return J([error: "no key binding key${P.name.capitalize()}"])
if (P.hold == null) {
  sync { KM.click(km.key) }
  Thread.sleep(120)
  return J([clicked: P.name])
}
def start = sync { km.setDown(true); player.position() }
Thread.sleep(P.hold as long)
def end = sync { km.setDown(false); player.position() }
return J([held: P.name, ms: P.hold, moved: Math.round(start.distanceTo(end) * 100) / 100.0,
          pos: [end.x, end.y, end.z]])
