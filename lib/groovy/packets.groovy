// mc-ai-e2e packets start|stop (the run supervisor calls it; use `mc-ai-e2e packets`, not `run`).
// Turns Fabric Packet Logger's file logging of every packet on (P.op 'start') or off; mc-ai-e2e
// filters and names them when it collects the files. Its classes are not remapped: reflection
// through the game's class loader. Returns the file it writes to now.
def real = { o -> try { o.getClass().getMethod('getTarget').invoke(o) } catch (NoSuchMethodException e) { o } }
def cl = real(mc).getClass().getClassLoader()
def Cfg
try {
  Cfg = Class.forName('dev.redstone.packetlogger.config.ModConfig', true, cl)
} catch (ClassNotFoundException e) {
  return J([error: 'the camera client has no Packet Logger mod (an old camera: it is reinstalled at its next start)'])
}
def Log = Class.forName('dev.redstone.packetlogger.logger.PacketLogger', true, cl)
def cfg = Cfg.getMethod('getInstance').invoke(null)
def field = { String n -> def f = Log.getDeclaredField(n); f.setAccessible(true); f }
def on = P.op == 'start'
if (on) {
  def every = new ArrayList([''])  // the logger keeps a packet whose name ends with an entry
  Cfg.getField('logMode').set(cfg, Enum.valueOf(Class.forName('dev.redstone.packetlogger.config.ModConfig$LogMode', true, cl), 'FILE'))
  Cfg.getField('deepLogging').setBoolean(cfg, true)
  Cfg.getField('selectedS2CPackets').set(cfg, every)
  Cfg.getField('selectedC2SPackets').set(cfg, new ArrayList(every))
  // Without its own (Yarn) names every packet prints as its class, an intermediary name that
  // mc-ai-e2e turns into the Mojang name: one naming for all packets.
  try { field('PACKET_NAMES').get(null).clear() } catch (UnsupportedOperationException e) { }
  synchronized (Log) {  // the next packet opens a new file
    field('currentLogFile').set(null, null)
    field('currentSessionId').set(null, null)
  }
}
Cfg.getField('logPackets').setBoolean(cfg, on)
return J([ok: true, logging: on, file: field('currentLogFile').get(null)?.toString()])
