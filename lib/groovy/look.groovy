// mc-ai-e2e run <run> look x=.. y=.. z=.. | entity=<id>  [use=true] [attack=true]
// Turn the player's head to the block centre (or the entity's eyes/centre), wait a tick so the
// crosshair target updates, then optionally right-click (startUseItem) or left-click
// (startAttack) exactly as the mouse buttons would. Returns what the crosshair hit.
def Vec3 = java.type('net.minecraft.world.phys.Vec3')
def target = sync {
  if (P.entity != null) {
    def e = level.getEntity(P.entity as int)
    if (e == null) return null
    def bb = e.getBoundingBox()
    return [x: (bb.minX + bb.maxX) / 2, y: (bb.minY + bb.maxY) / 2, z: (bb.minZ + bb.maxZ) / 2]
  }
  [x: (P.x as double) + 0.5, y: (P.y as double) + 0.5, z: (P.z as double) + 0.5]
}
if (target == null) return J([error: "no entity ${P.entity}"])
sync {
  def eye = player.getEyePosition()
  def dx = target.x - eye.x, dy = target.y - eye.y, dz = target.z - eye.z
  player.setYRot((float) Math.toDegrees(Math.atan2(-dx, dz)))
  player.setXRot((float) Math.toDegrees(-Math.atan2(dy, Math.sqrt(dx * dx + dz * dz))))
}
Thread.sleep(120)  // mc.hitResult is recomputed every frame/tick
def hit = sync {
  def h = mc.hitResult, out = [type: h?.getType()?.toString()]
  if (out.type == 'BLOCK') { def p = h.getBlockPos(); out.block = level.getBlockState(p).getBlock().toString(); out.pos = [p.getX(), p.getY(), p.getZ()]; out.face = h.getDirection().toString() }
  if (out.type == 'ENTITY') { out.entity = h.getEntity().getId(); out.entityType = h.getEntity().getType().toString() }
  if (P.use) mc.startUseItem()
  if (P.attack) out.attacked = mc.startAttack()
  out.yaw = player.getYRot(); out.pitch = player.getXRot()
  out
}
return J(hit)
