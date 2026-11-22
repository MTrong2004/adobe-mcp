'use strict';
const {fail} = require('./dispatcher.js');
const MAX_SEEN = 2000;

// No host operation retry. Receipt retries only, until authenticated broker acknowledgment.
class BridgeLoop {
  constructor({fetch, dispatch, status = () => {}, now = () => Date.now() / 1000, heartbeatIntervalMs = 10000}) {
    this.fetch = fetch;
    this.dispatch = dispatch;
    this.status = status;
    this.now = now;
    this.heartbeatIntervalMs =
      typeof heartbeatIntervalMs === 'number' && Number.isFinite(heartbeatIntervalMs) && heartbeatIntervalMs >= 10
        ? heartbeatIntervalMs
        : 10000;
    this._heartbeatCancel = null;
    this.pending = null;
    this.seen = new Set();
    this.running = false;
    this.inFlight = false;
    this.loopActive = false;
    this.verified = false;
    this.generation = 0;
    this.token = '';
    this.base = 'http://127.0.0.1:8768';
  }

  _emit(message) {
    this.status(message, {
      running: this.running,
      inFlight: this.inFlight,
      pending: !!this.pending,
      verified: this.verified,
    });
  }

  configure(token) {
    if (this.inFlight || this.running || this.loopActive) {
      throw new Error('Stop connection and wait for the current operation first');
    }
    if (this.pending && this.token !== token) {
      throw new Error('A result awaits acknowledgment; reconnect with the same token');
    }
    if (typeof token !== 'string' || token.length < 32 || token.length > 512 || /[\s\x00-\x1f\x7f]/.test(token)) {
      throw new Error('Mã kết nối không hợp lệ');
    }
    if (this.token !== token) {
      this.verified = false;
    }
    this.token = token;
  }

  async request(endpoint, payload) {
    // UXP compatibility: prefer modern deadline API; older embedded engines need a controller.
    let timer;
    const headers = {Authorization: 'Bearer ' + this.token};
    const options = {method: payload !== undefined ? 'POST' : 'GET', headers};
    if (payload !== undefined) {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(payload);
    }
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
      options.signal = AbortSignal.timeout(5000);
    } else if (typeof AbortController !== 'undefined') {
      const controller = new AbortController();
      options.signal = controller.signal;
      timer = setTimeout(() => controller.abort(), 5000);
    }
    try {
      const response = await this.fetch(this.base + endpoint, options);
      if (!response.ok) {
        const err = new Error('Không thể kết nối (' + response.status + ')');
        err.status = response.status;
        throw err;
      }
      return await response.json();
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  async verifyHealth() {
    const health = await this.request('/health');
    if (!health || health.success !== true || health.app !== 'premiere' || health.protocol !== 1) {
      throw new Error('Dịch vụ không đúng ứng dụng hoặc phiên bản');
    }
    this.verified = true;
    return health;
  }

  async connect(token) {
    if (token !== undefined) this.configure(token);
    await this.verifyHealth();
    this._emit('Đã kết nối. Sẵn sàng nhận thao tác.');
    return true;
  }

  async deliverPending() {
    if (!this.pending) return true;
    const ack = await this.request('/result', this.pending);
    if (ack && ack.success === true) {
      this.pending = null;
      this._emit('Đã gửi kết quả. Đang chờ yêu cầu.');
      return true;
    }
    const code = ack && ack.error && ack.error.code;
    if (code === 'unknown_job' || code === 'conflicting_result') {
      this.pending = null;
      this._emit('Bridge không còn nhận diện mã công việc (có thể đã khởi động lại); đã xóa hàng đợi.');
      return true;
    }
    throw new Error('Đang giữ kết quả; chưa được xác nhận');
  }

  async tick() {
    if (this.inFlight) return;
    this.inFlight = true;
    const generation = this.generation;
    try {
      if (this.pending) {
        await this.deliverPending();
        return;
      }
      if (!this.verified) {
        await this.verifyHealth();
      }
      const next = await this.request('/next');
      if (!next || !Object.prototype.hasOwnProperty.call(next, 'job')) {
        throw new Error('Phản hồi công việc không hợp lệ');
      }
      const job = next.job;
      if (!job) {
        this._emit('Đã kết nối. Sẵn sàng nhận thao tác.');
        return;
      }
      if (
        typeof job.id !== 'string' ||
        !job.id ||
        typeof job.operation !== 'string' ||
        !job.args ||
        typeof job.args !== 'object' ||
        Array.isArray(job.args) ||
        typeof job.expires_at !== 'number' ||
        !Number.isFinite(job.expires_at)
      ) {
        throw new Error('Công việc không hợp lệ');
      }
      if (this.seen.has(job.id)) {
        // Cannot reconstruct an acknowledged result; never execute a duplicate ID.
        this.pending = {id: job.id, result: fail('duplicate_job', 'Job ID already executed in this panel session', true)};
        await this.deliverPending();
        return;
      }
      if (this.seen.size >= MAX_SEEN) {
        this.seen.delete(this.seen.values().next().value);
      }
      this.seen.add(job.id);
      let result;
      if (generation !== this.generation) {
        result = fail('cancelled', 'Stopped before host execution', false);
      } else if (job.expires_at <= this.now()) {
        result = fail('expired', 'Job expired before execution', false);
      } else {
        this._emit('Đang thực hiện thao tác trong Premiere…');
        const intervalMs =
          typeof job.lease_seconds === 'number' && Number.isFinite(job.lease_seconds) && job.lease_seconds > 0
            ? Math.max(10, Math.min(this.heartbeatIntervalMs, Math.floor((job.lease_seconds * 1000) / 3)))
            : this.heartbeatIntervalMs;
        let hbActive = true;
        let hbInFlight = false;
        let hbTimer = null;
        const cancelHeartbeat = () => {
          hbActive = false;
          if (hbTimer !== null) {
            clearTimeout(hbTimer);
            hbTimer = null;
          }
          if (this._heartbeatCancel === cancelHeartbeat) {
            this._heartbeatCancel = null;
          }
        };
        const scheduleHeartbeat = () => {
          if (!hbActive) return;
          hbTimer = setTimeout(sendHeartbeat, intervalMs);
        };
        const sendHeartbeat = async () => {
          hbTimer = null;
          if (!hbActive || hbInFlight) return;
          hbInFlight = true;
          try {
            const res = await this.request('/heartbeat', {id: job.id});
            if (!hbActive) return;
            if (res && res.success === false) {
              const code = res.error && res.error.code;
              if (
                code === 'unknown_job' ||
                code === 'conflicting_result' ||
                code === 'already_completed' ||
                code === 'timeout' ||
                res.outcome_unknown
              ) {
                cancelHeartbeat();
                return;
              }
            }
          } catch (err) {
            if (!hbActive) return;
            if (err && (err.status === 401 || err.status === 403)) {
              this.stop();
              cancelHeartbeat();
              return;
            }
          } finally {
            hbInFlight = false;
          }
          scheduleHeartbeat();
        };
        this._heartbeatCancel = cancelHeartbeat;
        scheduleHeartbeat();
        try {
          result = await this.dispatch(job.operation, job.args);
        } catch (_) {
          result = fail('host_error', 'Host execution rejected; inspect Premiere before retrying', true);
        } finally {
          cancelHeartbeat();
        }
        if (!result || typeof result !== 'object' || Array.isArray(result)) {
          result = fail('invalid_result', 'Host returned an invalid result', true);
        }
      }
      this.pending = {id: job.id, result};
      this._emit('Đang chờ xác nhận kết quả…');
      await this.deliverPending();
    } finally {
      this.inFlight = false;
    }
  }

  async start() {
    if (this.running || this.loopActive) return;
    this.running = true;
    this.loopActive = true;
    try {
      while (this.running) {
        try {
          await this.tick();
        } catch (err) {
          if (err && (err.status === 401 || err.status === 403)) {
            this.stop();
            this._emit('Mã kết nối bị từ chối (' + err.status + '). Đã dừng kết nối.');
            break;
          }
          this._emit(
            this.pending
              ? 'Mất kết nối. Kết quả đang được giữ; sẽ gửi lại khi kết nối phục hồi.'
              : 'Chưa kết nối. Kiểm tra dịch vụ và mã kết nối.'
          );
        }
        if (this.running) await new Promise(resolve => setTimeout(resolve, 500));
      }
    } finally {
      this.loopActive = false;
    }
  }

  stop() {
    this.running = false;
    this.generation++;
  }

  destroy() {
    this.stop();
    if (this._heartbeatCancel) {
      this._heartbeatCancel();
    }
  }
}

module.exports = {BridgeLoop, MAX_SEEN};
