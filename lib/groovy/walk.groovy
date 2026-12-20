// mc-ai-e2e run <run> walk blocks=<n> [key=up|down|left|right] [sprint=true] [jump=true] [sneak=true]
// Hold a movement key (real input, not a teleport) until the player moved n blocks
// horizontally, or 15 s passed. Optional sprint/jump/sneak are held alongside.
def km = sync { mc.options."key${(P.key ?: 'up').capitalize()}" }
def extra = sync { [P.sprint ? mc.options.keySprint : null, P.jump ? mc.options.keyJump : null, P.sneak ? mc.options.keyShift : null].findAll { it != null } }
def start = sync { extra.each { it.setDown(true) }; km.setDown(true); player.position() }
def t0 = System.currentTimeMillis(), dist = 0d
while (System.currentTimeMillis() - t0 < 15000) {
  Thread.sleep(50)
  dist = sync { def p = player.position(); Math.hypot(p.x - start.x, p.z - start.z) }
  if (dist >= (P.blocks as double)) break
}
def end = sync { km.setDown(false); extra.each { it.setDown(false) }; player.position() }
return J([moved: Math.round(dist * 100) / 100.0, ms: System.currentTimeMillis() - t0, pos: [end.x, end.y, end.z],
          ok: dist >= (P.blocks as double)])
