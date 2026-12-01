import { afterEach, describe, expect, it } from 'vitest';
import { OumvRuntime } from '../src/runtime.js';
import { Dispatcher } from '../src/transport/dispatcher.js';
import { createWorkspace } from './helpers/workspace.js';

/**
 * §3 (wire 1.6.0) cancellation used to be a canned answer: the runtime
 * advertised `sessions.cancel` but nothing was ever in flight. These tests pin
 * the real contract: an interruptible build is aborted and its own request
 * answers -32008 reason="cancelled"; a finished or unknown id stays a result.
 */
describe('oumv/cancel (wire 1.6.0)', () => {
  let cleanup = () => {};
  afterEach(() => cleanup());

  async function setup(buildCommand?: string) {
    const workspace = createWorkspace();
    cleanup = () => workspace.cleanup();
    const dispatcher = new Dispatcher(new OumvRuntime({ workspaceDir: workspace.dir, buildCommand }));
    const handshake: any = await dispatcher.dispatch({ id: 1, method: 'oumv/handshake', params: {} });
    return { dispatcher, sessionId: handshake.result.sessionId as string };
  }

  it('cancels an in-flight build and answers the original request -32008', async () => {
    const { dispatcher, sessionId } = await setup('sleep 5');
    const pending = dispatcher.dispatch({
      id: 2,
      method: 'oumv/build',
      params: { sessionId, requestId: 'op-1' },
    });
    await new Promise((resolve) => setTimeout(resolve, 150));

    const cancel: any = await dispatcher.dispatch({
      id: 3,
      method: 'oumv/cancel',
      params: { sessionId, requestId: 'op-1' },
    });
    expect(cancel.result).toEqual({ cancelled: true, requestId: 'op-1' });

    const built: any = await pending;
    expect(built.error?.code).toBe(-32008);
    expect(built.error?.data?.reason).toBe('cancelled');
  });

  it('an unknown id is a result and a finished id reports finished', async () => {
    const { dispatcher, sessionId } = await setup('true');

    const unknown: any = await dispatcher.dispatch({
      id: 2,
      method: 'oumv/cancel',
      params: { sessionId, requestId: 'never-started' },
    });
    expect(unknown.result).toEqual({ cancelled: false, requestId: 'never-started' });

    const built: any = await dispatcher.dispatch({
      id: 3,
      method: 'oumv/build',
      params: { sessionId, requestId: 'op-done' },
    });
    expect(built.result.status).toBe('passed');

    const late: any = await dispatcher.dispatch({
      id: 4,
      method: 'oumv/cancel',
      params: { sessionId, requestId: 'op-done' },
    });
    expect(late.result).toEqual({ cancelled: false, requestId: 'op-done', finished: true });
  });

  it('target last with nothing in flight is finished, and no id is -32011', async () => {
    const { dispatcher, sessionId } = await setup('true');

    const last: any = await dispatcher.dispatch({
      id: 2,
      method: 'oumv/cancel',
      params: { sessionId, target: 'last' },
    });
    expect(last.result).toEqual({ cancelled: false, finished: true });

    const missing: any = await dispatcher.dispatch({
      id: 3,
      method: 'oumv/cancel',
      params: { sessionId },
    });
    expect(missing.error?.code).toBe(-32011);
    expect(missing.error?.data?.reason).toBe('request_id_required');
  });
});
