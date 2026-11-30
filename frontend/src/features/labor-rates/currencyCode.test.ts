import { describe, it, expect } from 'vitest';
import { fixLikelyCountryCode, isValidCurrencyCode, sanitizeCurrencyInput } from './currencyCode';

describe('código de moeda da mão de obra', () => {
  it('BRA (país) não é moeda; BRL é; vazio é aceito', () => {
    expect(isValidCurrencyCode('BRA')).toBe(false);
    expect(isValidCurrencyCode('BRL')).toBe(true);
    expect(isValidCurrencyCode('')).toBe(true);
    expect(isValidCurrencyCode('XX')).toBe(false);
    expect(isValidCurrencyCode('B1L')).toBe(false);
  });
  it('corrige apenas BRA -> BRL e não converte outras moedas', () => {
    expect(fixLikelyCountryCode('BRA')).toBe('BRL');
    expect(fixLikelyCountryCode('USD')).toBe('USD');
    expect(fixLikelyCountryCode('BRL')).toBe('BRL');
  });
  it('sanitiza a digitação: letras, maiúsculas, 3 caracteres', () => {
    expect(sanitizeCurrencyInput('br$l1x')).toBe('BRL');
    expect(sanitizeCurrencyInput(' usd ')).toBe('USD');
  });
});
