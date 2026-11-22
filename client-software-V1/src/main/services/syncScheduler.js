const { EventEmitter } = require('node:events');
const { SyncStore, computeNextRunAt } = require('./syncStore');

/** Retry soon when the machine is offline instead of waiting until the next calendar slot. */
const OFFLINE_RETRY_MS = 2 * 60 * 1000;
const OFFLINE_RETRY_CAP_MS = 10 * 60 * 1000;

class SyncScheduler extends EventEmitter {
  constructor() {
    super();
    this.store = new SyncStore();
    this.timer = null;
    this.runSync = null;
    this.isOnlineCheck = null;
    this.running = false;
    this.pendingDue = false;
    this.offlineAttempts = 0;
  }

  async init(runSync, options = {}) {
    await this.store.init();
    this.runSync = runSync || this.runSync;
    if (typeof options.isOnlineCheck === 'function') {
      this.isOnlineCheck = options.isOnlineCheck;
    }
    this.refreshTimer();
    return this;
  }

  getSchedule() {
    return this.store.getSchedule();
  }

  async setSchedule(schedule) {
    await this.store.init();
    const next = await this.store.setSchedule(schedule);
    this.pendingDue = false;
    this.offlineAttempts = 0;
    this.refreshTimer();
    return next;
  }

  /**
   * Called when device health flips online. If a scheduled run was deferred
   * because the machine was offline, run as soon as it reconnects.
   */
  notifyOnline(deviceId) {
    const schedule = this.getSchedule();
    if (!schedule.enabled || !this.pendingDue) {
      return;
    }
    if (schedule.deviceId && deviceId && schedule.deviceId !== deviceId) {
      return;
    }
    clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.executeScheduledSync().catch((error) => {
        console.error('Deferred auto backup failed after reconnect:', error);
      });
    }, 1500);
  }

  refreshTimer() {
    clearTimeout(this.timer);
    this.timer = null;

    const schedule = this.getSchedule();
    if (!schedule.enabled || !schedule.nextRunAt) {
      return;
    }

    const delay = Math.max(new Date(schedule.nextRunAt).getTime() - Date.now(), 1000);
    this.timer = setTimeout(() => {
      this.executeScheduledSync().catch((error) => {
        console.error('Scheduled auto backup failed:', error);
      });
    }, delay);
  }

  offlineRetryDelayMs() {
    const attempt = Math.min(this.offlineAttempts, 4);
    return Math.min(OFFLINE_RETRY_MS * Math.max(1, attempt), OFFLINE_RETRY_CAP_MS);
  }

  async scheduleOfflineRetry(schedule) {
    this.pendingDue = true;
    this.offlineAttempts += 1;
    const delayMs = this.offlineRetryDelayMs();
    const nextRunAt = new Date(Date.now() + delayMs).toISOString();
    await this.store.setSchedule({
      ...schedule,
      nextRunAt
    });
    this.refreshTimer();
  }

  async advanceCalendar(schedule) {
    this.pendingDue = false;
    this.offlineAttempts = 0;
    const updated = {
      ...schedule,
      lastRunAt: new Date().toISOString(),
      nextRunAt: computeNextRunAt(schedule).toISOString()
    };
    await this.store.setSchedule(updated);
    this.refreshTimer();
  }

  isUnreachableResult(result, errorMessage) {
    if (result && (result.unreachable || result.deferred)) {
      return true;
    }
    const message = String((result && result.error) || errorMessage || '');
    return /offline|did not respond|unable to reach|ECONNREFUSED|network/i.test(message);
  }

  async executeScheduledSync() {
    const schedule = this.getSchedule();

    if (!schedule.enabled || !this.runSync) {
      this.refreshTimer();
      return;
    }

    if (this.running) {
      this.pendingDue = true;
      const nextRunAt = new Date(Date.now() + 30000).toISOString();
      await this.store.setSchedule({ ...schedule, nextRunAt });
      this.refreshTimer();
      return;
    }

    // Gate before busy lock: machine offline → soft defer, no overlay freeze.
    if (typeof this.isOnlineCheck === 'function') {
      let online = false;
      try {
        online = Boolean(await this.isOnlineCheck());
      } catch (_error) {
        online = false;
      }
      if (!online) {
        const payload = {
          ok: false,
          deferred: true,
          unreachable: true,
          error: 'Machine is offline or not responding. Auto backup paused until it comes online.'
        };
        this.emit('finish', payload);
        await this.scheduleOfflineRetry(schedule);
        return;
      }
    }

    this.running = true;
    try {
      this.emit('start', { scheduled: true });
      const result = await this.runSync({ scheduled: true, mode: 'all' });

      if (this.isUnreachableResult(result)) {
        this.emit('finish', {
          ok: false,
          deferred: true,
          unreachable: true,
          error: (result && result.error)
            || 'Machine became unreachable during auto backup. Will retry when online.'
        });
        await this.scheduleOfflineRetry(schedule);
        return;
      }

      this.emit('finish', result);
      await this.advanceCalendar(schedule);
    } catch (error) {
      const message = error.message || String(error);
      if (this.isUnreachableResult(null, message)) {
        this.emit('finish', {
          ok: false,
          deferred: true,
          unreachable: true,
          error: message
        });
        await this.scheduleOfflineRetry(schedule);
        return;
      }
      this.emit('finish', {
        ok: false,
        error: message
      });
      await this.advanceCalendar(schedule);
    } finally {
      this.running = false;
    }
  }
}

module.exports = {
  SyncScheduler,
  OFFLINE_RETRY_MS
};
