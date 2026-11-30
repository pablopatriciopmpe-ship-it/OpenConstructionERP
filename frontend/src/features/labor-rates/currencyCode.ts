// Evolux Obras: o campo Moeda da mão de obra é texto livre; códigos que NÃO são ISO 4217 (ex.: "BRA", o código de país do
// Brasil digitado no lugar de "BRL") produziam "BRA 30,00" e gravavam moeda inválida.

type IntlWithCurrencies = { supportedValuesOf?: (key: string) => string[] };

const ISO_CODES: Set<string> | null = (() => {
  try {
    const list = (Intl as unknown as IntlWithCurrencies).supportedValuesOf?.('currency');
    return list && list.length > 0 ? new Set(list) : null;
  } catch {
    return null;
  }
})();

/** Só letras, em maiúsculas, no máximo 3 (o campo aceita exatamente um código). */
export function sanitizeCurrencyInput(value: string): string {
  return value.replace(/[^a-zA-Z]/g, '').toUpperCase().slice(0, 3);
}

/** Vazio é aceito (taxa sem moeda); senão tem de ser um código ISO 4217 conhecido. */
export function isValidCurrencyCode(code: string): boolean {
  if (code === '') return true;
  if (!/^[A-Z]{3}$/.test(code)) return false;
  return ISO_CODES ? ISO_CODES.has(code) : true;
}

/** "BRA" (código de país) só pode significar o real: corrige para "BRL"; qualquer outro valor passa como está. */
export function fixLikelyCountryCode(code: string): string {
  return code === 'BRA' ? 'BRL' : code;
}
