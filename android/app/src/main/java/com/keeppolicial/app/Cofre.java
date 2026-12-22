package com.keeppolicial.app;

import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;

import java.security.GeneralSecurityException;
import java.security.KeyStore;
import java.util.Arrays;

import javax.crypto.AEADBadTagException;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * Cifra os dados guardados no aparelho (fichas offline, fila de envio, fotos) com
 * AES-256-GCM. A chave fica no Android Keystore e nao sai do aparelho: copiar os
 * arquivos do app para outro lugar nao revela nada.
 */
final class Cofre {
    private static final String CHAVE = "keep_cofre";
    private static final int TAM_IV = 12;
    private static final int TENTATIVAS = 3;
    private static SecretKey chaveEmMemoria;

    /** Os dados nao puderam ser abertos (chave invalidada, arquivo corrompido). */
    static class FalhaCofre extends Exception {
        /** true: o Keystore falhou agora (pode funcionar depois); false: o dado esta perdido. */
        final boolean transitorio;

        FalhaCofre(Throwable causa, boolean transitorio) {
            super("Dados locais ilegíveis", causa);
            this.transitorio = transitorio;
        }
    }

    private Cofre() {
    }

    static byte[] cifrar(byte[] claro) throws FalhaCofre {
        Exception ultima = null;
        for (int tentativa = 1; tentativa <= TENTATIVAS; tentativa++) {
            try {
                Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
                c.init(Cipher.ENCRYPT_MODE, chave(true));
                byte[] iv = c.getIV();
                byte[] ct = c.doFinal(claro);
                byte[] saida = new byte[iv.length + ct.length];
                System.arraycopy(iv, 0, saida, 0, iv.length);
                System.arraycopy(ct, 0, saida, iv.length, ct.length);
                return saida;
            } catch (GeneralSecurityException | RuntimeException e) {
                ultima = e;
                esquecerChave();
                esperar(tentativa);
            }
        }
        Diag.e("Cofre", "falha ao cifrar", ultima);
        throw new FalhaCofre(ultima, true);
    }

    static byte[] decifrar(byte[] cifrado) throws FalhaCofre {
        if (cifrado == null || cifrado.length <= TAM_IV) throw new FalhaCofre(null, false);
        Exception ultima = null;
        for (int tentativa = 1; tentativa <= TENTATIVAS; tentativa++) {
            try {
                Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
                c.init(Cipher.DECRYPT_MODE, chave(false), new GCMParameterSpec(128,
                        Arrays.copyOfRange(cifrado, 0, TAM_IV)));
                return c.doFinal(cifrado, TAM_IV, cifrado.length - TAM_IV);
            } catch (AEADBadTagException e) {
                // conteudo corrompido ou cifrado com outra chave: repetir nao adianta
                Diag.e("Cofre", "dado ilegivel (corrompido ou de outra chave)", e);
                throw new FalhaCofre(e, false);
            } catch (GeneralSecurityException | RuntimeException e) {
                ultima = e;
                esquecerChave();
                esperar(tentativa);
            }
        }
        Diag.e("Cofre", "falha ao decifrar (Keystore indisponivel)", ultima);
        throw new FalhaCofre(ultima, true);
    }

    private static void esperar(int tentativa) {
        if (tentativa >= TENTATIVAS) return;
        try {
            Thread.sleep(60L * tentativa);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static synchronized void esquecerChave() {
        chaveEmMemoria = null;
    }

    /**
     * Sincronizado: duas threads gerando a chave ao mesmo tempo substituiriam uma a outra.
     * So a cifragem cria a chave; decifrar sem chave e falha (nunca cria outra por cima).
     */
    private static synchronized SecretKey chave(boolean criar) throws GeneralSecurityException {
        if (chaveEmMemoria != null) return chaveEmMemoria;
        try {
            KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
            ks.load(null);
            if (ks.containsAlias(CHAVE)) {
                SecretKey k = (SecretKey) ks.getKey(CHAVE, null);
                if (k == null) throw new GeneralSecurityException("chave indisponivel");
                chaveEmMemoria = k;
                return k;
            }
            if (!criar) throw new GeneralSecurityException("chave ausente");
            KeyGenerator g = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES,
                    "AndroidKeyStore");
            g.init(new KeyGenParameterSpec.Builder(CHAVE,
                    KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                    .setKeySize(256)
                    .build());
            chaveEmMemoria = g.generateKey();
            return chaveEmMemoria;
        } catch (java.io.IOException e) {
            throw new GeneralSecurityException(e);
        }
    }
}
