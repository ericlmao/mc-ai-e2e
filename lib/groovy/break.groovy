// mc-ai-e2e run <run> break x=.. y=.. z=.. [face=up]
// Mine the block like a held left button: startDestroyBlock, then continueDestroyBlock every
// tick (with arm swings) until the block is air or 20 s passed. Aim first with the look script
// if the server checks the line of sight.
def BP = java.type('net.minecraft.core.BlockPos')
def Dir = java.type('net.minecraft.core.Direction')
def Hand = java.type('net.minecraft.world.InteractionHand')
def pos = BP(P.x as int, P.y as int, P.z as int), face = Dir.valueOf((P.face ?: 'up').toUpperCase())
def before = sync { def b = level.getBlockState(pos).getBlock().toString(); mc.gameMode.startDestroyBlock(pos, face); player.swing(Hand.MAIN_HAND); b }
def t0 = System.currentTimeMillis(), air = false
while (!air && System.currentTimeMillis() - t0 < 20000) {
  Thread.sleep(50)
  air = sync { if (!level.getBlockState(pos).isAir()) { mc.gameMode.continueDestroyBlock(pos, face); player.swing(Hand.MAIN_HAND) }; level.getBlockState(pos).isAir() }
}
sync { mc.gameMode.stopDestroyBlock() }
return J([block: before, broken: air, ms: System.currentTimeMillis() - t0])
