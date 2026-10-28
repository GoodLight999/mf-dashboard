// [fork] 接続先ホストを設定可能に（既定は上流と同一の moneyforward.com）。
// MF_BASE_HOST    : ME本体のホスト (例: moneyforward.com / mizuho.x.moneyforward.com)
// MF_ID_BASE_HOST : MFIDログインのホスト (未指定時は id.<MF_BASE_HOST>)
const forkEnv =
  (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env ?? {};
const MF_BASE_HOST = forkEnv.MF_BASE_HOST || "moneyforward.com";
const ID_BASE_HOST = forkEnv.MF_ID_BASE_HOST || `id.${MF_BASE_HOST}`;
const BASE_URL = `https://${MF_BASE_HOST}`;
const ID_BASE_URL = `https://${ID_BASE_HOST}`;

// [fork] ログインフロー種別。
// - "mfid": 上流既定。MFID (id.<host>) 二段階でログインする。
// - "legacy": 旧来型 ME フォーム（email+password 同一画面・ME 本体の /users/sign_in）。
//   みずほ版はこの型（2026-10-28 実測: /sign_in は HTTP 500、id.<host> は DNS 解決不可、
//   /users/sign_in が実ログインページ）。
// 既定ホスト (moneyforward.com) は mfid、それ以外のホストは legacy。
// MF_LOGIN_FLOW=mfid|legacy で明示上書きできる。
export const mfLoginFlow: "mfid" | "legacy" =
  forkEnv.MF_LOGIN_FLOW === "mfid" || forkEnv.MF_LOGIN_FLOW === "legacy"
    ? forkEnv.MF_LOGIN_FLOW
    : MF_BASE_HOST === "moneyforward.com"
      ? "mfid"
      : "legacy";

export const mfUrls = {
  /** トップページ */
  home: `${BASE_URL}/`,
  /** 家計簿（収支詳細） */
  cashFlow: `${BASE_URL}/cf`,
  /** 家計簿（月次収支） */
  monthlyCashFlow: `${BASE_URL}/cf/monthly`,
  /** 資産推移 */
  assetHistory: `${BASE_URL}/bs/history`,
  /** ポートフォリオ */
  portfolio: `${BASE_URL}/bs/portfolio`,
  /** 負債 */
  liability: `${BASE_URL}/bs/liability`,
  /** 口座一覧 */
  accounts: `${BASE_URL}/accounts`,
  /** 予算 */
  spendingTargets: `${BASE_URL}/spending_targets/edit`,
  /** カテゴリ設定 */
  categoryRules: `${BASE_URL}/profile/rule`,
  /** ME ログイン [fork] legacy フローでは /users/sign_in（mfid のときは上流同一の /sign_in） */
  signIn: `${BASE_URL}${mfLoginFlow === "legacy" ? "/users/sign_in" : "/sign_in"}`,

  auth: {
    /** MFID ログインページ（[fork] legacy フローでは使用しない） */
    signIn: `${ID_BASE_URL}/sign_in`,
    /** MFID パスワード入力ページ（[fork] legacy フローでは使用しない） */
    password: `${ID_BASE_URL}/sign_in/password`,
  },

  /** [fork] ME 本体のホスト名（ログイン完了判定の regex 組立に使用） */
  meHost: MF_BASE_HOST,
  /** [fork] MFID のホスト名（mfid フロー完了判定の regex 組立に使用・legacy では未使用） */
  idHost: ID_BASE_HOST,

  /** 口座詳細ページURL を生成 */
  accountDetail(mfId: string, type: "show" | "show_manual" = "show"): string {
    return `${BASE_URL}/accounts/${type}/${mfId}`;
  },
} as const;
