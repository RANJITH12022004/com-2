const { ipcMain } = require('electron');
const { IPC_CHANNELS } = require('../../shared/constants');
const { SyncScheduler } = require('../services/syncScheduler');
const { SyncStore } = require('../services/syncStore');
const { runDeviceSync } = require('../services/syncService');
const { getActiveClient, deviceMonitor } = require('./deviceHandlers');
const { probeDeviceHealth } = require('../services/deviceHealth');

const syncScheduler = new SyncScheduler();
const syncStore = new SyncStore();

let syncMutex = Promise.resolve();
let syncActive = false;

function failure(error) {
  return {
    ok: false,
    error: error.message || String(error)
  };
}

function sendToWindow(mainWindow, channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(channel, payload);
  }
}

async function isActiveDeviceOnline() {
  try {
    const { device } = await getActiveClient({ includeToken: false });
    const snap = deviceMonitor.getSnapshot()[device.id];
    // Trust a fresh positive health sample, otherwise probe once.
    if (snap && snap.online && snap.checkedAt) {
      const ageMs = Date.now() - Date.parse(snap.checkedAt);
      if (Number.isFinite(ageMs) && ageMs >= 0 && ageMs < 20000) {
        return true;
      }
    }
    const health = await probeDeviceHealth(device);
    return Boolean(health && health.ok);
  } catch (_error) {
    return false;
  }
}

async function executeSync({ mode = 'all', scheduled = false } = {}) {
  if (syncActive) {
    return {
      ok: false,
      deferred: true,
      unreachable: false,
      error: 'A sync is already running. Please wait for it to finish.'
    };
  }

  const run = async () => {
    syncActive = true;
    try {
      if (scheduled) {
        const online = await isActiveDeviceOnline();
        if (!online) {
          return {
            ok: false,
            deferred: true,
            unreachable: true,
            error: 'Machine is offline or not responding. Auto backup will retry when it reconnects.'
          };
        }
      }

      const { device, client } = await getActiveClient();
      const result = await runDeviceSync({
        client,
        device,
        syncStore,
        mode
      });

      return {
        ok: result.ok !== false,
        unreachable: Boolean(result.unreachable),
        data: result,
        error: result.ok === false
          ? (result.reports && result.reports.message)
            || (result.audit && result.audit.message)
            || 'Sync completed with errors.'
          : undefined
      };
    } finally {
      syncActive = false;
    }
  };

  // Serialize sync jobs so scheduled + manual cannot overlap.
  const next = syncMutex.then(run, run);
  syncMutex = next.then(() => undefined, () => undefined);
  return next;
}

function registerSyncHandlers(mainWindow, setSyncInProgress) {
  syncScheduler.on('start', (payload) => {
    if (typeof setSyncInProgress === 'function') {
      setSyncInProgress(true);
    }
    sendToWindow(mainWindow, IPC_CHANNELS.SYNC_SCHEDULE_STARTED, payload);
  });

  syncScheduler.on('finish', (payload) => {
    if (typeof setSyncInProgress === 'function') {
      setSyncInProgress(false);
    }
    sendToWindow(mainWindow, IPC_CHANNELS.SYNC_SCHEDULE_FINISHED, payload);
  });

  // Resume deferred auto backup when the machine comes back online.
  deviceMonitor.on('update', (snapshot) => {
    Object.values(snapshot || {}).forEach((entry) => {
      if (entry && entry.online && entry.deviceId) {
        syncScheduler.notifyOnline(entry.deviceId);
      }
    });
  });

  syncScheduler.init(
    () => executeSync({ mode: 'all', scheduled: true }),
    { isOnlineCheck: isActiveDeviceOnline }
  ).catch((error) => {
    console.error('Sync scheduler failed to initialize:', error);
  });

  ipcMain.handle(IPC_CHANNELS.SYNC_RUN, async (_event, options = {}) => {
    try {
      const mode = options.mode || 'all';
      return await executeSync({ mode, scheduled: false });
    } catch (error) {
      return failure(error);
    }
  });

  ipcMain.handle(IPC_CHANNELS.SYNC_STATE_GET, async () => {
    try {
      const { device } = await getActiveClient();
      const state = await syncStore.getDeviceState(device.id);
      return {
        ok: true,
        data: {
          deviceId: device.id,
          savePath: device.savePath,
          ...state
        }
      };
    } catch (error) {
      return failure(error);
    }
  });

  ipcMain.handle(IPC_CHANNELS.SYNC_SCHEDULE_GET, async () => {
    try {
      await syncScheduler.init(
        () => executeSync({ mode: 'all', scheduled: true }),
        { isOnlineCheck: isActiveDeviceOnline }
      );
      return { ok: true, data: syncScheduler.getSchedule() };
    } catch (error) {
      return failure(error);
    }
  });

  ipcMain.handle(IPC_CHANNELS.SYNC_SCHEDULE_SET, async (_event, schedule) => {
    try {
      const { device } = await getActiveClient();
      const payload = {
        ...schedule,
        deviceId: device.id,
        enabled: schedule.enabled === true
      };
      return { ok: true, data: await syncScheduler.setSchedule(payload) };
    } catch (error) {
      return failure(error);
    }
  });

  ipcMain.handle(IPC_CHANNELS.SYNC_BUSY_SET, async (_event, busy) => {
    if (typeof setSyncInProgress === 'function') {
      setSyncInProgress(Boolean(busy));
    }
    return { ok: true, data: { syncInProgress: Boolean(busy) } };
  });
}

module.exports = {
  registerSyncHandlers
};
