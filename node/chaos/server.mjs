// Minimal Express host for the chaos harness: no routes, just the OUMV runtime.
// CHAOS_PORT is injected by chaos/kill_mid_edit.py; the workspace comes from
// TOKENSAFE_CERT_WORKSPACE, which the harness sets for every adapter.
import express from 'express';
import { OumvRuntime, mountTokensafe } from '../dist/index.js';

const workspace = process.env.TOKENSAFE_CERT_WORKSPACE || process.cwd();
const port = Number(process.env.CHAOS_PORT || 7331);
const app = express();
app.use(express.json({ limit: '64mb' }));
const runtime = new OumvRuntime({ workspaceDir: workspace });
mountTokensafe(app, { runtime });
app.listen(port, '127.0.0.1');
