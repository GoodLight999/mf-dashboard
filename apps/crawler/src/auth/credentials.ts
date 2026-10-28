import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";
import { createClient, type Client } from "@1password/sdk";
import { debug, error } from "../logger.js";

interface Credentials {
  username: string;
  password: string;
}

// [fork] 1Password 以外の認証情報ソース（追加のみ・上流互換）。
// 優先順位:
//   1) 環境変数 MF_EMAIL / MF_PASSWORD（両方設定されているときだけ使う）
//   2) 認証情報ファイル MF_CREDENTIALS_FILE（既定: ~/.secrets/mf_mizuho.txt、
//      1行目=メールアドレス / 2行目=パスワード）
//   3) 従来どおり 1Password
// getOTP() の挙動は従来どおり（1Password のみ）。
const DEFAULT_CREDENTIALS_FILE = path.join(homedir(), ".secrets", "mf_mizuho.txt");

/**
 * 認証情報ファイル（1行目=メールアドレス / 2行目=パスワード）を読む。
 * 読めない・形式不正のときは null を返す（フォールバック/エラー判断は呼び出し側）。
 */
function readCredentialsFile(filePath: string): Credentials | null {
  let raw: string;
  try {
    raw = readFileSync(filePath, "utf8");
  } catch {
    return null;
  }

  const lines = raw
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => line.replace(/\r$/, ""));

  // 末尾の空行を除去（改行のみの終端を許容）
  while (lines.length > 0 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  if (lines.length < 2 || !lines[0] || !lines[1]) {
    return null;
  }
  return { username: lines[0], password: lines[1] };
}

// 1Password SDK client (singleton)
let _opClient: Client | null = null;

/**
 * 1Password SDK クライアントを取得する
 */
async function getOpClient(): Promise<Client> {
  if (_opClient) {
    return _opClient;
  }

  const token = process.env.OP_SERVICE_ACCOUNT_TOKEN;
  if (!token) {
    error("OP_SERVICE_ACCOUNT_TOKEN が設定されていません");
    process.exit(1);
  }

  debug("1Password SDK クライアントを初期化しています...");
  _opClient = await createClient({
    auth: token,
    integrationName: "mf-dashboard",
    integrationVersion: "1.0.0",
  });

  return _opClient;
}

export async function getCredentials(): Promise<Credentials> {
  // [fork] 1) 環境変数 MF_EMAIL / MF_PASSWORD
  const envEmail = process.env.MF_EMAIL?.trim();
  const envPassword = process.env.MF_PASSWORD;
  if (envEmail && envPassword) {
    debug("環境変数 MF_EMAIL / MF_PASSWORD から認証情報を取得しています...");
    return { username: envEmail, password: envPassword };
  }
  if (envEmail || envPassword) {
    // 片方だけの指定は設定漏れの可能性が高いため、1Password へ黙ってフォールバックさせない
    throw new Error(
      "MF_EMAIL と MF_PASSWORD が片方のみ設定されています。両方設定するか、両方とも外してください",
    );
  }

  // [fork] 2) 認証情報ファイル（既定: ~/.secrets/mf_mizuho.txt）
  const credentialsFile = process.env.MF_CREDENTIALS_FILE?.trim() || DEFAULT_CREDENTIALS_FILE;
  const fromFile = readCredentialsFile(credentialsFile);
  if (fromFile) {
    debug(`認証情報ファイルから取得しています... (${credentialsFile})`);
    return fromFile;
  }
  if (process.env.MF_CREDENTIALS_FILE?.trim()) {
    // 明示指定されたファイルが読めない/形式不正のときはエラー。
    // 既定パスにファイルが存在しないだけの場合は、従来どおり 1Password へフォールバックする。
    throw new Error(`認証情報ファイルを読めないか形式が不正です: ${credentialsFile}`);
  }

  // 3) 従来どおり 1Password
  const vault = process.env.OP_VAULT || "";
  const item = process.env.OP_ITEM || "";

  const client = await getOpClient();

  debug("1Password から認証情報を取得しています...");
  const [username, password] = await Promise.all([
    client.secrets.resolve(`op://${vault}/${item}/username`),
    client.secrets.resolve(`op://${vault}/${item}/password`),
  ]);

  if (!username || !password) {
    throw new Error("Failed to get credentials from 1Password");
  }

  return { username, password };
}

export async function getOTP(): Promise<string> {
  const vault = process.env.OP_VAULT || "";
  const item = process.env.OP_ITEM || "";
  const totpField = process.env.OP_TOTP_FIELD || "";

  if (!totpField) {
    throw new Error("OP_TOTP_FIELD が設定されていません");
  }

  const client = await getOpClient();

  debug("1Password から OTP を取得しています...");
  const otp = await client.secrets.resolve(`op://${vault}/${item}/${totpField}?attribute=totp`);

  if (!otp) {
    throw new Error("OTP の取得に失敗しました");
  }

  return otp;
}

/**
 * テスト用: クライアントをリセット
 */
export function _resetOpClient(): void {
  _opClient = null;
}
