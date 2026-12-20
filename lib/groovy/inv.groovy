// mc-ai-e2e inv: inventory (0-35, hotbar 0-8), armour, offhand, selected slot and the held item.
def ES = java.type('net.minecraft.world.entity.EquipmentSlot')
return J(sync {
  def inv = player.getInventory(), full = P.json as boolean
  def items = []
  (0..35).each { i -> def st = inv.getItem(i); if (!st.isEmpty()) items << [idx: i, item: itemInfo(st, full)] }
  def armor = [:]
  [head: ES.HEAD, chest: ES.CHEST, legs: ES.LEGS, feet: ES.FEET].each { k, v -> armor[k] = itemInfo(player.getItemBySlot(v), full) }
  [selected: inv.getSelectedSlot(), held: itemInfo(player.getMainHandItem(), true),
   offhand: itemInfo(player.getOffhandItem(), full), armor: armor, items: items]
})
