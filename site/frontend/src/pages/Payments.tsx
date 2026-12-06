import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Dialog, DialogClose, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { CustomSelect } from "../Controls";
import { Icon } from "../icons";
import { api, fmtDate, json, Me } from "../api";
import { ListSkeleton, PageSkeleton, SkeletonText } from "../Skeletons";
import { toast, toastError } from "../Toaster";

type ProviderName = "yookassa" | "robokassa" | "enot" | "lava" | "tybee_pay" | "manual";

type ProviderConfigItem = {
  provider: ProviderName;
  label: string;
  configured: boolean;
  enabled: boolean;
  public_config: Record<string, unknown>;
  secrets_set: Record<string, boolean>;
  secret_fields: string[];
  updated_at: string | null;
  webhook_path: string | null;
};

type PaymentSettingsResponse = {
  active_provider: ProviderName;
  encryption_configured: boolean;
  providers: Record<ProviderName, ProviderConfigItem>;
};

type TestConnectionResponse = {
  ok: boolean;
  message: string;
};

type ManualClient = {
  id: number;
  name: string;
  username: string | null;
  source: string | null;
};

type ProofAttachment = {
  id: number;
  name: string;
  mime: string;
  size: number;
  is_image: boolean;
  url: string;
  available: boolean;
};

type ManualOrderItem = {
  id: number;
  order_id: number;
  title: string;
  type: string;
  status: string;
  price: number | null;
  payment_provider: string | null;
  created_at: string | null;
  updated_at: string | null;
  cover: string | null;
  thread_id: number | null;
  client: ManualClient;
  proof_attachment: ProofAttachment | null;
};

type ManualUnbanItem = {
  id: number;
  payment_id: number;
  amount: number;
  status: string;
  provider: string | null;
  created_at: string | null;
  cover: string | null;
  thread_id: number | null;
  client: ManualClient;
  proof_attachment: ProofAttachment | null;
};

type ManualPendingResponse = {
  total: number;
  orders: ManualOrderItem[];
  unban_payments: ManualUnbanItem[];
};

const PROVIDERS: { id: ProviderName; label: string; description: string }[] = [
  { id: "yookassa", label: "ЮKassa", description: "Приём оплат через API ЮKassa" },
  { id: "robokassa", label: "Robokassa", description: "Классическая платёжная форма Robokassa" },
  { id: "enot", label: "Enot.io", description: "Инвойсы и вебхуки Enot.io" },
  { id: "lava", label: "Lava", description: "Выставление счетов через Lava Business" },
  { id: "tybee_pay", label: "Tybee Pay", description: "Оплата по ссылке на tybee.ru" },
  { id: "manual", label: "Ручная проверка", description: "Перевод по реквизитам с проверкой чека сотрудником" },
];

const MANUAL_STATUS_LABELS: Record<string, string> = {
  payment_review: "На проверке",
  awaiting_payment: "Ожидает оплаты",
  review: "На проверке",
};

const fmtSize = (n: number) =>
  n >= 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)} МБ` : n >= 1024 ? `${Math.round(n / 1024)} КБ` : `${n} Б`;

const fmtRubInt = (value: number | null | undefined) =>
  value != null ? `${value.toLocaleString("ru-RU")} ₽` : "—";

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Скопировано");
  } catch {
    toastError("Не удалось скопировать в буфер обмена");
  }
}

/** Displays a payment proof image (in a lightbox) or downloadable file via authenticated fetch. */
function ProofAttachmentView({ attachment }: { attachment: ProofAttachment }) {
  const [open, setOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => () => {
    if (blobUrl) URL.revokeObjectURL(blobUrl);
  }, [blobUrl]);

  const download = (url: string) => {
    const link = document.createElement("a");
    link.href = url;
    link.download = attachment.name || "receipt";
    link.click();
  };

  const show = async (action: "view" | "download") => {
    if (blobUrl) {
      if (attachment.is_image && action === "view") setOpen(true);
      else download(blobUrl);
      return;
    }
    setLoading(true);
    setError("");
    try {
      const response = await fetch(attachment.url, { credentials: "same-origin", cache: "no-store" });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(typeof body.detail === "string" ? body.detail : "Не удалось загрузить файл");
      }
      const url = URL.createObjectURL(await response.blob());
      setBlobUrl(url);
      if (attachment.is_image && action === "view") setOpen(true);
      else download(url);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось загрузить файл");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="att-file">
      <Icon name="clip" />
      <span>{attachment.name || "Чек оплаты"}</span>
      {attachment.size > 0 && <small className="muted">{fmtSize(attachment.size)}</small>}
      {attachment.available || blobUrl ? (
        <div className="att-actions">
          {attachment.is_image && (
            <Button type="button" className="ghost sm" disabled={loading} onClick={() => void show("view")}>
              {loading ? "Загрузка…" : "Посмотреть"}
            </Button>
          )}
          <Button type="button" className="ghost sm" disabled={loading} onClick={() => void show("download")}>
            {loading && !attachment.is_image ? "Загрузка…" : "Скачать"}
          </Button>
        </div>
      ) : (
        <small className="muted">Файл недоступен</small>
      )}
      {error && <small className="error">{error}</small>}
      {attachment.is_image && blobUrl && (
        <Dialog open={open} onOpenChange={setOpen}>
          <DialogContent variant="lightbox" className="app-dialog image-viewer" aria-describedby={undefined} showCloseButton={false}>
            <DialogTitle className="sr-only">{attachment.name || "Чек оплаты"}</DialogTitle>
            <div className="image-viewer-bar">
              <span className="image-viewer-name" title={attachment.name || "Чек оплаты"}>
                {attachment.name || "Чек оплаты"}
              </span>
              <div className="image-viewer-actions">
                <Button type="button" className="ghost sm" onClick={() => download(blobUrl)}>Скачать</Button>
                <DialogClose className="image-viewer-close" aria-label="Закрыть изображение">
                  <span aria-hidden="true">×</span>
                </DialogClose>
              </div>
            </div>
            <div className="image-viewer-stage">
              <img src={blobUrl} alt={attachment.name || "Чек оплаты"} />
            </div>
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}

/** Secret password input with placeholder reflecting whether a secret is already stored. */
function SecretField({
  label,
  isSet,
  value,
  onChange,
  placeholderEmpty,
}: {
  label: string;
  isSet: boolean;
  value: string;
  onChange: (value: string) => void;
  placeholderEmpty: string;
}) {
  return (
    <label>
      <span>
        {label}{" "}
        {isSet && <span className="muted">— сохранён, оставьте пустым, чтобы не менять</span>}
      </span>
      <Input
        type="password"
        autoComplete="new-password"
        maxLength={512}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={isSet ? "Сохранён (оставьте пустым, чтобы не менять)" : placeholderEmpty}
      />
    </label>
  );
}

/** Technical webhook and redirect URLs block with copy buttons for automatic providers. */
function TechnicalUrlsCard({ provider }: { provider: Exclude<ProviderName, "manual"> }) {
  const origin = window.location.origin;
  const rows: { label: string; url: string }[] = [
    { label: "Webhook URL", url: `${origin}/payments/${provider}/webhook` },
    { label: "Success URL", url: `${origin}/payments/success` },
    { label: "Fail URL", url: `${origin}/payments/fail` },
  ];
  if (provider === "robokassa") {
    rows.push({ label: "Result URL (legacy Robokassa)", url: `${origin}/robokassa/result` });
  }
  return (
    <Card className="card">
      <h2>Технические URL</h2>
      <div className="fields">
        {rows.map((row) => (
          <div key={row.url}>
            <div className="field-head">
              <small className="muted">{row.label}</small>
              <Button type="button" className="ghost sm" onClick={() => void copyText(row.url)}>
                Копировать
              </Button>
            </div>
            <pre className="details">{row.url}</pre>
          </div>
        ))}
      </div>
    </Card>
  );
}

type ProviderFormProps = {
  provider: ProviderName;
  config: ProviderConfigItem;
  encryptionConfigured: boolean;
  onSaved: () => void;
};

const MANUAL_STRUCTURED_KEYS = [
  "sbp_phone",
  "card_number",
  "account_number",
  "bank_name",
  "recipient_name",
  "extra_requisites",
] as const;

type ManualFieldsState = {
  sbpPhone: string;
  cardNumber: string;
  accountNumber: string;
  bankName: string;
  recipientName: string;
  extraRequisites: string;
};

const cleanSingleLine = (value: string) => value.trim().replace(/\s+/g, " ");

function formatManualRequisites(fields: ManualFieldsState): string {
  const sbpPhone = cleanSingleLine(fields.sbpPhone);
  const cardNumber = cleanSingleLine(fields.cardNumber);
  const accountNumber = cleanSingleLine(fields.accountNumber);
  const bankName = cleanSingleLine(fields.bankName);
  const recipientName = cleanSingleLine(fields.recipientName);
  const extraRequisites = fields.extraRequisites.trim();

  const lines: string[] = [];
  if (sbpPhone) lines.push(`СБП: ${sbpPhone}`);
  if (cardNumber) lines.push(`Карта: ${cardNumber}`);
  if (accountNumber) lines.push(`Счёт: ${accountNumber}`);
  if (bankName) lines.push(`Банк: ${bankName}`);
  if (recipientName) lines.push(`Получатель: ${recipientName}`);
  if (extraRequisites) lines.push(extraRequisites);
  return lines.join("\n");
}

function readManualFields(p: Record<string, unknown>): ManualFieldsState {
  const hasStructured = MANUAL_STRUCTURED_KEYS.some((key) => Object.prototype.hasOwnProperty.call(p, key));
  if (hasStructured) {
    return {
      sbpPhone: String(p.sbp_phone ?? ""),
      cardNumber: String(p.card_number ?? ""),
      accountNumber: String(p.account_number ?? ""),
      bankName: String(p.bank_name ?? ""),
      recipientName: String(p.recipient_name ?? ""),
      extraRequisites: String(p.extra_requisites ?? ""),
    };
  }
  const legacyRequisites = String(p.requisites ?? "").trim();
  return {
    sbpPhone: "",
    cardNumber: "",
    accountNumber: "",
    bankName: "",
    recipientName: "",
    extraRequisites: legacyRequisites,
  };
}

/** Configuration form and connection tester for a single payment provider. */
function ProviderSettingsForm({ provider, config, encryptionConfigured, onSaved }: ProviderFormProps) {
  const pub = config.public_config ?? {};
  const secretsSet = config.secrets_set ?? {};
  const requiresEncryption = provider !== "manual";
  const saveBlockedByEncryption = requiresEncryption && !encryptionConfigured;
  const initialManual = readManualFields(pub);

  // Public config state
  const [shopId, setShopId] = useState(String(pub.shop_id ?? ""));
  const [returnUrl, setReturnUrl] = useState(String(pub.return_url ?? ""));
  const [hashAlgorithm, setHashAlgorithm] = useState(String(pub.hash_algorithm ?? "MD5"));
  const [isTest, setIsTest] = useState(Boolean(pub.is_test ?? false));
  const [expireMinutes, setExpireMinutes] = useState(String(pub.expire_minutes ?? 60));
  const [successUrl, setSuccessUrl] = useState(String(pub.success_url ?? ""));
  const [failUrl, setFailUrl] = useState(String(pub.fail_url ?? ""));
  const [hookUrl, setHookUrl] = useState(String(pub.hook_url ?? ""));
  const defaultTybeeCallback = `${window.location.origin}/payments/tybee_pay/webhook`;
  const [callbackUrl, setCallbackUrl] = useState(String(pub.callback_url ?? defaultTybeeCallback));
  const [sbpPhone, setSbpPhone] = useState(initialManual.sbpPhone);
  const [cardNumber, setCardNumber] = useState(initialManual.cardNumber);
  const [accountNumber, setAccountNumber] = useState(initialManual.accountNumber);
  const [bankName, setBankName] = useState(initialManual.bankName);
  const [recipientName, setRecipientName] = useState(initialManual.recipientName);
  const [extraRequisites, setExtraRequisites] = useState(initialManual.extraRequisites);
  const [instruction, setInstruction] = useState(String(pub.instruction ?? ""));
  const [requireReceipt, setRequireReceipt] = useState(pub.require_receipt !== false);
  const [manualValidationError, setManualValidationError] = useState("");

  // Secret fields state (never pre-filled by server)
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [testResult, setTestResult] = useState<TestConnectionResponse | null>(null);

  // Sync public fields when server config reloads for this provider
  useEffect(() => {
    const p = config.public_config ?? {};
    const m = readManualFields(p);
    setShopId(String(p.shop_id ?? ""));
    setReturnUrl(String(p.return_url ?? ""));
    setHashAlgorithm(String(p.hash_algorithm ?? "MD5"));
    setIsTest(Boolean(p.is_test ?? false));
    setExpireMinutes(String(p.expire_minutes ?? 60));
    setSuccessUrl(String(p.success_url ?? ""));
    setFailUrl(String(p.fail_url ?? ""));
    setHookUrl(String(p.hook_url ?? ""));
    setCallbackUrl(String(p.callback_url ?? defaultTybeeCallback));
    setSbpPhone(m.sbpPhone);
    setCardNumber(m.cardNumber);
    setAccountNumber(m.accountNumber);
    setBankName(m.bankName);
    setRecipientName(m.recipientName);
    setExtraRequisites(m.extraRequisites);
    setInstruction(String(p.instruction ?? ""));
    setRequireReceipt(p.require_receipt !== false);
    setManualValidationError("");
    setSecrets({});
    setTestResult(null);
  }, [provider, config.updated_at, defaultTybeeCallback]);

  const setSecret = (field: string, value: string) => {
    setSecrets((prev) => ({ ...prev, [field]: value }));
  };

  const manualRequisites = formatManualRequisites({
    sbpPhone,
    cardNumber,
    accountNumber,
    bankName,
    recipientName,
    extraRequisites,
  });
  const manualCombinedLen = manualRequisites.length + instruction.trim().length;
  const manualRequisitesTooLong = manualRequisites.length > 400;
  const manualCombinedTooLong = manualCombinedLen > 650;
  const manualHasDestination = Boolean(
    sbpPhone.trim() || cardNumber.trim() || accountNumber.trim() || extraRequisites.trim(),
  );

  const buildPayload = (): { public_config: Record<string, unknown>; secrets: Record<string, string> } => {
    const filteredSecrets: Record<string, string> = {};
    for (const [k, v] of Object.entries(secrets)) {
      if (v.trim()) filteredSecrets[k] = v.trim();
    }
    if (provider === "yookassa") {
      return {
        public_config: { shop_id: shopId.trim(), return_url: returnUrl.trim() },
        secrets: filteredSecrets,
      };
    }
    if (provider === "robokassa") {
      return {
        public_config: { shop_id: shopId.trim(), hash_algorithm: hashAlgorithm, is_test: isTest },
        secrets: filteredSecrets,
      };
    }
    if (provider === "enot" || provider === "lava") {
      return {
        public_config: {
          shop_id: shopId.trim(),
          expire_minutes: Number(expireMinutes),
          success_url: successUrl.trim(),
          fail_url: failUrl.trim(),
          hook_url: hookUrl.trim(),
        },
        secrets: filteredSecrets,
      };
    }
    if (provider === "tybee_pay") {
      return { public_config: { callback_url: callbackUrl.trim() }, secrets: filteredSecrets };
    }
    return {
      public_config: {
        requisites: manualRequisites,
        sbp_phone: cleanSingleLine(sbpPhone),
        card_number: cleanSingleLine(cardNumber),
        account_number: cleanSingleLine(accountNumber),
        bank_name: cleanSingleLine(bankName),
        recipient_name: cleanSingleLine(recipientName),
        extra_requisites: extraRequisites.trim(),
        instruction: instruction.trim(),
        require_receipt: requireReceipt,
      },
      secrets: {},
    };
  };

  const save = useMutation({
    mutationFn: () => api<ProviderConfigItem>(`/api/payments/providers/${provider}`, json("PUT", buildPayload())),
    onSuccess: () => {
      setSecrets({});
      setTestResult(null);
      setManualValidationError("");
      onSaved();
      toast(`Настройки «${config.label}» сохранены`);
    },
    onError: (err: Error) => toastError(err.message),
  });

  const test = useMutation({
    mutationFn: () => api<TestConnectionResponse>(`/api/payments/providers/${provider}/test`, { method: "POST" }),
    onSuccess: (res) => {
      setTestResult(res);
      if (res.ok) toast(res.message || "Подключение успешно");
      else toastError(res.message || "Проверка не пройдена");
    },
    onError: (err: Error) => {
      const res = { ok: false, message: err.message };
      setTestResult(res);
      toastError(err.message);
    },
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (provider === "manual" && !manualHasDestination) {
      setManualValidationError(
        "Укажите хотя бы один способ перевода: телефон СБП, номер карты, номер счёта или дополнительные реквизиты",
      );
      return;
    }
    setManualValidationError("");
    save.mutate();
  };

  return (
    <>
      <Card className="card">
        <div className="head">
          <div>
            <h2 style={{ margin: 0 }}>{config.label}</h2>
            {config.updated_at && <small className="muted">Обновлено: {fmtDate(config.updated_at)}</small>}
          </div>
          <span className={`badge ${config.configured ? "ok" : "off"}`}>
            {config.configured ? "Настроено" : "Не настроено"}
          </span>
        </div>

        <form className={provider === "manual" ? "form form-wide" : "form"} onSubmit={onSubmit}>
          {provider === "yookassa" && (
            <>
              <label>Shop ID
                <Input value={shopId} onChange={(e) => setShopId(e.target.value)} maxLength={128} autoComplete="off" required />
              </label>
              <label>Return URL (куда вернуть клиента после оплаты)
                <Input value={returnUrl} onChange={(e) => setReturnUrl(e.target.value)} maxLength={500} placeholder="https://..." autoComplete="off" required />
              </label>
              <SecretField
                label="Secret Key"
                isSet={Boolean(secretsSet.secret_key)}
                value={secrets.secret_key ?? ""}
                onChange={(v) => setSecret("secret_key", v)}
                placeholderEmpty="live_... или test_..."
              />
            </>
          )}

          {provider === "robokassa" && (
            <>
              <label>Идентификатор магазина (shop_id / MerchantLogin)
                <Input value={shopId} onChange={(e) => setShopId(e.target.value)} maxLength={64} autoComplete="off" required />
              </label>
              <label>Алгоритм расчёта хэша
                <CustomSelect value={hashAlgorithm} onChange={(e) => setHashAlgorithm(e.target.value)}>
                  {["MD5", "SHA1", "SHA256", "SHA512"].map((alg) => (
                    <option key={alg} value={alg}>{alg}</option>
                  ))}
                </CustomSelect>
              </label>
              <label className="row-actions" style={{ flexDirection: "row", alignItems: "center", justifyContent: "flex-start" }}>
                <Switch checked={isTest} onCheckedChange={setIsTest} />
                <span>Тестовый режим (IsTest=1)</span>
              </label>
              <SecretField
                label="Пароль №1"
                isSet={Boolean(secretsSet.password1)}
                value={secrets.password1 ?? ""}
                onChange={(v) => setSecret("password1", v)}
                placeholderEmpty="Введите Пароль №1"
              />
              <SecretField
                label="Пароль №2"
                isSet={Boolean(secretsSet.password2)}
                value={secrets.password2 ?? ""}
                onChange={(v) => setSecret("password2", v)}
                placeholderEmpty="Введите Пароль №2"
              />
            </>
          )}

          {provider === "tybee_pay" && (
            <>
              <label>Публичный HTTPS URL вебхука
                <Input type="url" value={callbackUrl} onChange={(e) => setCallbackUrl(e.target.value)} maxLength={500} required />
              </label>
              <SecretField
                label="API-ключ Tybee Pay"
                isSet={Boolean(secretsSet.api_key)}
                value={secrets.api_key ?? ""}
                onChange={(v) => setSecret("api_key", v)}
                placeholderEmpty="typ_live_… или typ_test_…"
              />
              <small className="muted">В режиме live тестовый ключ тоже создаёт реальные ссылки.</small>
            </>
          )}

          {(provider === "enot" || provider === "lava") && (
            <>
              <label>Shop ID
                <Input value={shopId} onChange={(e) => setShopId(e.target.value)} maxLength={128} autoComplete="off" required />
              </label>
              <label>Срок жизни счёта (минуты, {provider === "enot" ? "10–43200" : "1–43200"})
                <Input
                  type="number"
                  min={provider === "enot" ? 10 : 1}
                  max={43200}
                  value={expireMinutes}
                  onChange={(e) => setExpireMinutes(e.target.value)}
                  required
                />
              </label>
              <label>Success URL (необязательно)
                <Input value={successUrl} onChange={(e) => setSuccessUrl(e.target.value)} maxLength={500} placeholder="https://..." autoComplete="off" />
              </label>
              <label>Fail URL (необязательно)
                <Input value={failUrl} onChange={(e) => setFailUrl(e.target.value)} maxLength={500} placeholder="https://..." autoComplete="off" />
              </label>
              <label>Hook URL (необязательно)
                <Input value={hookUrl} onChange={(e) => setHookUrl(e.target.value)} maxLength={500} placeholder="https://..." autoComplete="off" />
              </label>
              {provider === "enot" ? (
                <>
                  <SecretField
                    label="API Key"
                    isSet={Boolean(secretsSet.api_key)}
                    value={secrets.api_key ?? ""}
                    onChange={(v) => setSecret("api_key", v)}
                    placeholderEmpty="Введите API Key"
                  />
                  <SecretField
                    label="Webhook Secret"
                    isSet={Boolean(secretsSet.webhook_secret)}
                    value={secrets.webhook_secret ?? ""}
                    onChange={(v) => setSecret("webhook_secret", v)}
                    placeholderEmpty="Введите Webhook Secret"
                  />
                </>
              ) : (
                <>
                  <SecretField
                    label="Secret Key"
                    isSet={Boolean(secretsSet.secret_key)}
                    value={secrets.secret_key ?? ""}
                    onChange={(v) => setSecret("secret_key", v)}
                    placeholderEmpty="Введите Secret Key"
                  />
                  <SecretField
                    label="Webhook Key"
                    isSet={Boolean(secretsSet.webhook_key)}
                    value={secrets.webhook_key ?? ""}
                    onChange={(v) => setSecret("webhook_key", v)}
                    placeholderEmpty="Введите Webhook Key"
                  />
                </>
              )}
            </>
          )}

          {provider === "manual" && (
            <>
              <small className="muted">
                Заполните нужные поля — минимум один способ перевода (СБП, карта, счёт или доп. реквизиты).
              </small>
              <div className="form-grid-2">
                <label>Телефон для СБП
                  <Input
                    type="text"
                    inputMode="tel"
                    maxLength={32}
                    autoComplete="off"
                    value={sbpPhone}
                    onChange={(e) => {
                      setSbpPhone(e.target.value);
                      setManualValidationError("");
                    }}
                    placeholder="+7 999 000-00-00"
                  />
                </label>
                <label>Номер карты
                  <Input
                    type="text"
                    inputMode="numeric"
                    maxLength={32}
                    autoComplete="off"
                    value={cardNumber}
                    onChange={(e) => {
                      setCardNumber(e.target.value);
                      setManualValidationError("");
                    }}
                    placeholder="2200 7000 0000 1234"
                  />
                </label>
                <label>Банк
                  <Input
                    type="text"
                    maxLength={80}
                    autoComplete="off"
                    value={bankName}
                    onChange={(e) => {
                      setBankName(e.target.value);
                      setManualValidationError("");
                    }}
                    placeholder="Т-Банк, Сбербанк, Альфа-Банк"
                  />
                </label>
                <label>Получатель
                  <Input
                    type="text"
                    maxLength={100}
                    autoComplete="off"
                    value={recipientName}
                    onChange={(e) => {
                      setRecipientName(e.target.value);
                      setManualValidationError("");
                    }}
                    placeholder="Иван И. или ИП Иванов И.И."
                  />
                </label>
              </div>
              <label>Номер счёта (необязательно)
                <Input
                  type="text"
                  inputMode="numeric"
                  maxLength={64}
                  autoComplete="off"
                  value={accountNumber}
                  onChange={(e) => {
                    setAccountNumber(e.target.value);
                    setManualValidationError("");
                  }}
                  placeholder="40817810000000000000"
                />
              </label>
              <label>Дополнительные реквизиты (необязательно)
                <Textarea
                  rows={2}
                  maxLength={200}
                  value={extraRequisites}
                  onChange={(e) => {
                    setExtraRequisites(e.target.value);
                    setManualValidationError("");
                  }}
                  placeholder="Например: БИК, ссылка на оплату или комментарий к переводу"
                />
              </label>
              {manualRequisites.length > 0 && (
                <div>
                  <small className="muted">Как реквизиты увидит клиент</small>
                  <pre className="details">{manualRequisites}</pre>
                </div>
              )}
              <label>Инструкция для клиента (необязательно)
                <Textarea
                  rows={3}
                  maxLength={400}
                  value={instruction}
                  onChange={(e) => setInstruction(e.target.value)}
                  placeholder="Поясните клиенту, как оплатить и отправить чек"
                />
              </label>
              <small className={manualRequisitesTooLong || manualCombinedTooLong ? "error" : "muted"}>
                {manualCombinedLen} / 650 символов (ограничение подписи Telegram)
                {manualRequisitesTooLong
                  ? " — реквизиты превышают 400 символов"
                  : manualCombinedTooLong
                    ? " — сократите текст реквизитов или инструкции"
                    : ""}
              </small>
              <label className="row-actions" style={{ flexDirection: "row", alignItems: "center", justifyContent: "flex-start" }}>
                <Switch checked={requireReceipt} onCheckedChange={setRequireReceipt} />
                <span>Требовать фото или PDF-чек от клиента</span>
              </label>
            </>
          )}

          {manualValidationError && <p className="error">{manualValidationError}</p>}
          {save.isError && <p className="error">{save.error.message}</p>}
          {testResult && (
            <p className={testResult.ok ? "ok-text" : "error"}>
              {testResult.ok ? "✓ " : "✕ "}
              {testResult.message}
            </p>
          )}

          <div className="row-actions" style={{ justifyContent: "flex-start" }}>
            <Button
              type="submit"
              disabled={
                saveBlockedByEncryption ||
                save.isPending ||
                (provider === "manual" && (manualRequisitesTooLong || manualCombinedTooLong))
              }
            >
              {save.isPending ? "Сохраняем…" : "Сохранить"}
            </Button>
            <Button type="button" className="ghost" disabled={test.isPending} onClick={() => test.mutate()}>
              {test.isPending ? "Проверяем…" : "Проверить подключение"}
            </Button>
          </div>
        </form>
      </Card>

      {provider !== "manual" && provider !== "tybee_pay" && <TechnicalUrlsCard provider={provider} />}
    </>
  );
}

type RejectTarget =
  | { kind: "order"; id: number; title: string }
  | { kind: "unban"; id: number; title: string };

/** Manual payment verification queue for orders and unban fines. */
function ManualReviewSection({ canChat }: { canChat: boolean }) {
  const qc = useQueryClient();
  const pending = useQuery({
    queryKey: ["payments-manual-pending"],
    queryFn: () => api<ManualPendingResponse>("/api/payments/manual/pending"),
  });

  const [rejectTarget, setRejectTarget] = useState<RejectTarget | null>(null);
  const [reason, setReason] = useState("");
  const [targetStatus, setTargetStatus] = useState<"awaiting_payment" | "rejected">("awaiting_payment");

  const invalidateAll = () => {
    void qc.invalidateQueries({ queryKey: ["payments-manual-pending"] });
    void qc.invalidateQueries({ queryKey: ["support-thread"] });
    void qc.invalidateQueries({ queryKey: ["support-threads"] });
  };

  const approveOrder = useMutation({
    mutationFn: (orderId: number) => api(`/api/payments/manual/orders/${orderId}/approve`, { method: "POST" }),
    onSuccess: (_, orderId) => {
      invalidateAll();
      toast(`Оплата заказа #${orderId} подтверждена`);
    },
    onError: (err: Error) => toastError(err.message),
  });

  const approveUnban = useMutation({
    mutationFn: (paymentId: number) => api(`/api/payments/manual/unban/${paymentId}/approve`, { method: "POST" }),
    onSuccess: (_, paymentId) => {
      invalidateAll();
      toast(`Оплата разбана #${paymentId} подтверждена`);
    },
    onError: (err: Error) => toastError(err.message),
  });

  const reject = useMutation({
    mutationFn: () => {
      if (!rejectTarget) throw new Error("Не выбран платёж");
      if (rejectTarget.kind === "order") {
        return api(
          `/api/payments/manual/orders/${rejectTarget.id}/reject`,
          json("POST", { reason: reason.trim(), target_status: targetStatus }),
        );
      }
      return api(
        `/api/payments/manual/unban/${rejectTarget.id}/reject`,
        json("POST", { reason: reason.trim() }),
      );
    },
    onSuccess: () => {
      setRejectTarget(null);
      setReason("");
      setTargetStatus("awaiting_payment");
      invalidateAll();
      toast("Платёж отклонён");
    },
    onError: (err: Error) => toastError(err.message),
  });

  const openReject = (target: RejectTarget) => {
    setReason("");
    setTargetStatus("awaiting_payment");
    setRejectTarget(target);
  };

  const d = pending.data;
  const busy = approveOrder.isPending || approveUnban.isPending || reject.isPending;

  return (
    <>
      <div className="head">
        <div>
          <h2 style={{ margin: 0 }}>Ручная проверка оплат</h2>
          <p className="muted" style={{ margin: "4px 0 0" }}>
            Заказы и штрафы за разблокировку, ожидающие подтверждения сотрудником
          </p>
        </div>
        {d && (
          <span className={`badge ${d.total > 0 ? "wait" : "ok"}`}>
            Ожидают проверки: {d.total}
          </span>
        )}
      </div>

      {pending.isLoading ? (
        <ListSkeleton rows={4} />
      ) : pending.isError || !d ? (
        <Card className="card"><p className="error">Не удалось загрузить список оплат на проверку.</p></Card>
      ) : d.total === 0 ? (
        <Card className="card muted">Нет оплат, ожидающих ручной проверки</Card>
      ) : (
        <div className="fields">
          {d.orders.length > 0 && (
            <>
              <h3>Заказы ({d.orders.length})</h3>
              {d.orders.map((o) => (
                <Card key={`order-${o.id}`} className="card">
                  <div className="head" style={{ marginBottom: 8 }}>
                    <div>
                      <b>Заказ #{o.id} · {o.title}</b>
                      <div className="muted">
                        Сумма: <b>{fmtRubInt(o.price)}</b> ·{" "}
                        {o.client.name}
                        {o.client.username ? ` (@${o.client.username})` : ""}
                        {o.client.source === "avito" ? " · Avito" : ""}
                        {o.cover ? ` · обложка ${o.cover}` : ""}
                      </div>
                      <small className="muted">
                        Создан: {fmtDate(o.created_at)}
                        {o.updated_at ? ` · обновлён ${fmtDate(o.updated_at)}` : ""}
                      </small>
                    </div>
                    <span className="badge wait">{MANUAL_STATUS_LABELS[o.status] ?? o.status}</span>
                  </div>

                  {o.proof_attachment ? (
                    <ProofAttachmentView attachment={o.proof_attachment} />
                  ) : (
                    <p className="muted" style={{ fontSize: 13 }}>Чек не прикреплён</p>
                  )}

                  <div className="row-actions">
                    {canChat && o.thread_id != null && (
                      <Link className="btn ghost sm" to={`/support/${o.thread_id}`}>
                        Перейти в диалог
                      </Link>
                    )}
                    <Button
                      type="button"
                      className="bad sm"
                      disabled={busy}
                      onClick={() => openReject({ kind: "order", id: o.id, title: `Заказ #${o.id}` })}
                    >
                      Отклонить
                    </Button>
                    <Button
                      type="button"
                      className="sm"
                      disabled={busy}
                      onClick={() => approveOrder.mutate(o.id)}
                    >
                      Подтвердить оплату
                    </Button>
                  </div>
                </Card>
              ))}
            </>
          )}

          {d.unban_payments.length > 0 && (
            <>
              <h3>Штрафы разбана ({d.unban_payments.length})</h3>
              {d.unban_payments.map((p) => (
                <Card key={`unban-${p.id}`} className="card">
                  <div className="head" style={{ marginBottom: 8 }}>
                    <div>
                      <b>Разбан #{p.id}</b>
                      <div className="muted">
                        Сумма: <b>{fmtRubInt(p.amount)}</b> ·{" "}
                        {p.client.name}
                        {p.client.username ? ` (@${p.client.username})` : ""}
                        {p.cover ? ` · обложка ${p.cover}` : ""}
                      </div>
                      <small className="muted">Создан: {fmtDate(p.created_at)}</small>
                    </div>
                    <span className="badge wait">{MANUAL_STATUS_LABELS[p.status] ?? p.status}</span>
                  </div>

                  {p.proof_attachment ? (
                    <ProofAttachmentView attachment={p.proof_attachment} />
                  ) : (
                    <p className="muted" style={{ fontSize: 13 }}>Чек не прикреплён</p>
                  )}

                  <div className="row-actions">
                    {canChat && p.thread_id != null && (
                      <Link className="btn ghost sm" to={`/support/${p.thread_id}`}>
                        Перейти в диалог
                      </Link>
                    )}
                    <Button
                      type="button"
                      className="bad sm"
                      disabled={busy}
                      onClick={() => openReject({ kind: "unban", id: p.id, title: `Разбан #${p.id}` })}
                    >
                      Отклонить
                    </Button>
                    <Button
                      type="button"
                      className="sm"
                      disabled={busy}
                      onClick={() => approveUnban.mutate(p.id)}
                    >
                      Подтвердить оплату
                    </Button>
                  </div>
                </Card>
              ))}
            </>
          )}
        </div>
      )}

      {rejectTarget && (
        <Dialog open onOpenChange={(open) => { if (!open && !reject.isPending) setRejectTarget(null); }}>
          <DialogContent className="app-dialog" aria-describedby={undefined}>
            <form
              className="form"
              onSubmit={(e) => {
                e.preventDefault();
                reject.mutate();
              }}
            >
              <DialogTitle>Отклонить оплату · {rejectTarget.title}</DialogTitle>
              {rejectTarget.kind === "order" && (
                <label>Дальнейший статус заказа
                  <CustomSelect
                    value={targetStatus}
                    onChange={(e) => setTargetStatus(e.target.value as "awaiting_payment" | "rejected")}
                  >
                    <option value="awaiting_payment">Вернуть в ожидание оплаты</option>
                    <option value="rejected">Отклонить заказ</option>
                  </CustomSelect>
                </label>
              )}
              <label>Причина отказа (увидит клиент)
                <Textarea
                  rows={3}
                  maxLength={500}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="Например: чек не читается или неверная сумма"
                />
              </label>
              {reject.isError && <p className="error">{reject.error.message}</p>}
              <div className="row-actions">
                <Button type="button" className="ghost" disabled={reject.isPending} onClick={() => setRejectTarget(null)}>
                  Отмена
                </Button>
                <Button type="submit" className="bad" disabled={reject.isPending}>
                  {reject.isPending ? "Отклоняем…" : "Отклонить оплату"}
                </Button>
              </div>
            </form>
          </DialogContent>
        </Dialog>
      )}
    </>
  );
}

/** Payment providers configuration and manual payment verification page. */
export default function Payments() {
  const qc = useQueryClient();
  const me = useQuery({ queryKey: ["me"], queryFn: () => api<Me>("/api/auth/me") });
  const perms = me.data?.permissions ?? [];
  const hasManage = perms.includes("payments.manage");
  const hasApprove = perms.includes("payments.approve");
  const hasChat = perms.includes("support.chat");

  const [section, setSection] = useState<"settings" | "manual">("settings");
  const [providerTab, setProviderTab] = useState<ProviderName>("yookassa");

  const settings = useQuery({
    queryKey: ["payments-settings"],
    queryFn: () => api<PaymentSettingsResponse>("/api/payments/settings"),
    enabled: hasManage,
  });

  const pendingCount = useQuery({
    queryKey: ["payments-manual-pending"],
    queryFn: () => api<ManualPendingResponse>("/api/payments/manual/pending"),
    enabled: hasApprove,
  });

  const setActive = useMutation({
    mutationFn: (provider: ProviderName) => api("/api/payments/active", json("PUT", { provider })),
    onSuccess: (_, provider) => {
      const label = PROVIDERS.find((p) => p.id === provider)?.label ?? provider;
      void qc.invalidateQueries({ queryKey: ["payments-settings"] });
      toast(`Активная платёжная система: ${label}`);
    },
    onError: (err: Error) => toastError(err.message),
  });

  if (me.isLoading) return <PageSkeleton />;
  if (!hasManage && !hasApprove) {
    return (
      <div className="page">
        <Card className="card">
          <p className="error">Недостаточно прав для доступа к разделу «Платежи».</p>
        </Card>
      </div>
    );
  }

  const d = settings.data;
  const activeTab = hasManage ? section : "manual";

  return (
    <div className="page">
      <div className="head">
        <h1>Платежи</h1>
      </div>

      {hasManage && hasApprove && (
        <Tabs value={section} onValueChange={(v) => setSection(v as "settings" | "manual")}>
          <TabsList className="app-tabs">
            <TabsTrigger value="settings">Платёжные системы</TabsTrigger>
            <TabsTrigger value="manual">
              Ручная проверка
              {!!pendingCount.data?.total && (
                <span className="tab-count">{pendingCount.data.total}</span>
              )}
            </TabsTrigger>
          </TabsList>
        </Tabs>
      )}

      {activeTab === "settings" && hasManage && (
        <>
          {settings.isLoading ? (
            <Card className="card"><SkeletonText lines={4} /></Card>
          ) : settings.isError || !d ? (
            <Card className="card"><p className="error">Не удалось загрузить настройки платёжных систем.</p></Card>
          ) : (
            <>
              {!d.encryption_configured && (
                <Card className="card" style={{ marginBottom: 16 }}>
                  <p className="error" style={{ margin: 0 }}>
                    Не задан <code>WEB_SESSION_SECRET</code>. Укажите одинаковый секрет в процессах{" "}
                    <code>bot</code> и <code>site</code> — без него сохранение секретов платёжных провайдеров отключено.
                    Вкладка «Ручная проверка» остаётся доступной.
                  </p>
                </Card>
              )}

              <h2 style={{ marginTop: 0 }}>Выбор активной платёжной системы</h2>
              <div
                className="cards"
                style={{ gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))", marginBottom: 20 }}
              >
                {PROVIDERS.map((p) => {
                  const cfg = d.providers[p.id];
                  const isActive = d.active_provider === p.id;
                  const isConfigured = Boolean(cfg?.configured);
                  return (
                    <Card
                      key={p.id}
                      className="card stat"
                      style={{
                        display: "flex",
                        flexDirection: "column",
                        gap: 10,
                        borderColor: isActive ? "var(--accent)" : undefined,
                      }}
                    >
                      <div className="head" style={{ marginBottom: 0 }}>
                        <b style={{ fontSize: 16 }}>{p.label}</b>
                        <span className={`badge ${isActive ? "ok" : isConfigured ? "wait" : "off"}`}>
                          {isActive ? "Активна" : isConfigured ? "Настроено" : "Не настроено"}
                        </span>
                      </div>
                      <small style={{ textTransform: "none", letterSpacing: 0, fontWeight: 400 }}>
                        {p.description}
                      </small>
                      <div style={{ marginTop: "auto" }}>
                        <Button
                          type="button"
                          className={isActive ? "ghost sm" : "sm"}
                          disabled={isActive || !isConfigured || setActive.isPending}
                          title={!isConfigured ? "Сначала настройте провайдера" : undefined}
                          onClick={() => setActive.mutate(p.id)}
                        >
                          Сделать активной
                        </Button>
                      </div>
                    </Card>
                  );
                })}
              </div>

              <h2>Настройка провайдеров</h2>
              <Tabs value={providerTab} onValueChange={(v) => setProviderTab(v as ProviderName)}>
                <TabsList className="app-tabs">
                  {PROVIDERS.map((p) => (
                    <TabsTrigger key={p.id} value={p.id}>
                      {p.label}
                    </TabsTrigger>
                  ))}
                </TabsList>
              </Tabs>

              {PROVIDERS.map((p) => {
                if (providerTab !== p.id) return null;
                const cfg = d.providers[p.id];
                if (!cfg) return null;
                return (
                  <ProviderSettingsForm
                    key={p.id}
                    provider={p.id}
                    config={cfg}
                    encryptionConfigured={d.encryption_configured}
                    onSaved={() => {
                      void qc.invalidateQueries({ queryKey: ["payments-settings"] });
                    }}
                  />
                );
              })}
            </>
          )}
        </>
      )}

      {activeTab === "manual" && hasApprove && <ManualReviewSection canChat={hasChat} />}
    </div>
  );
}
