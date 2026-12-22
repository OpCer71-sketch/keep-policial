package com.keeppolicial.app;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.util.HashMap;
import java.util.Map;

/** Regras puras da importacao (sem Android nem org.json). */
public class ImportadorTest {
    private static final String CPF_A = "529.982.247-25";
    private static final String CPF_B = "111.444.777-35";

    private static Map<String, String> ficha(String nome, String alcunha, String cpf, String mae) {
        Map<String, String> m = new HashMap<>();
        m.put("nome", nome);
        m.put("alcunha", alcunha);
        m.put("cpf", cpf);
        m.put("mae", mae);
        return m;
    }

    @Test
    public void comportamentoSoAceitaListaFechada() {
        assertEquals("RESISTENTE_ATIVO", Importador.comportamento("Resistente Ativa"));
        assertEquals("RESISTENTE_ATIVO", Importador.comportamento("R.A."));
        assertEquals("RESISTENTE_ATIVO", Importador.comportamento("RESISTENTE_ATIVO"));
        assertEquals("RESISTENTE_PASSIVO", Importador.comportamento("resistentes passivos"));
        assertEquals("OBEDIENTE", Importador.comportamento(" Obediente "));
        assertEquals("", Importador.comportamento(""));
        assertNull(Importador.comportamento("cooperativo"));
        assertNull(Importador.comportamento("colaborativo"));
        assertNull(Importador.comportamento("inativo"));
        assertNull(Importador.comportamento("desobediente"));
    }

    @Test
    public void cpfValido() {
        assertTrue(Importador.cpfValido(CPF_A));
        assertTrue(Importador.cpfValido(CPF_B));
        assertFalse(Importador.cpfValido("529.982.247-24"));
        assertFalse(Importador.cpfValido("000.000.000-00"));
        assertFalse(Importador.cpfValido("123"));
    }

    @Test
    public void homonimosSoUnemComProva() {
        Importador.Identidade mesma = Importador.Identidade.MESMA;
        Importador.Identidade ambigua = Importador.Identidade.AMBIGUA;
        Importador.Identidade diferente = Importador.Identidade.DIFERENTE;
        // CPF
        assertEquals(mesma, comparar(ficha("Joao", "", CPF_A, ""), ficha("J. Silva", "", CPF_A, "")));
        assertEquals(diferente, comparar(ficha("Joao", "", CPF_A, ""), ficha("Joao", "", CPF_B, "")));
        assertEquals(ambigua, comparar(ficha("Joao", "", CPF_A, "Ana"), ficha("Joao", "", CPF_B, "Ana")));
        assertEquals(ambigua, comparar(ficha("Joao", "", CPF_A, "Ana"), ficha("Joao", "", "", "Ana")));
        // nome e mae
        assertEquals(mesma, comparar(ficha("João", "", "", "Ána"), ficha("JOAO", "", "", "ana")));
        assertEquals(ambigua, comparar(ficha("Joao", "", "", ""), ficha("Joao", "", "", "")));
        assertEquals(ambigua, comparar(ficha("Joao", "", "", "Ana"), ficha("Joao", "", "", "")));
        assertEquals(ambigua, comparar(ficha("Joao", "", "", "Não informado"),
                ficha("Joao", "", "", "Não informado")));
        assertEquals(diferente, comparar(ficha("Joao", "", "", "Ana"), ficha("Joao", "", "", "Rita")));
        // so alcunha
        assertEquals(ambigua, comparar(ficha("", "Ze", "", ""), ficha("", "Zé", "", "")));
        assertEquals(diferente, comparar(ficha("", "Ze", "", ""), ficha("", "Tico", "", "")));
    }

    @Test
    public void conteudoIdenticoNaoDuplica() {
        assertTrue(Importador.mesmosDados(ficha("", "Zé", "", ""), ficha("", "Ze", "", "")));
        assertFalse(Importador.mesmosDados(ficha("", "Zé", "", ""), ficha("Jose", "Zé", "", "")));
    }

    private static Importador.Identidade comparar(Map<String, String> a, Map<String, String> b) {
        return Importador.comparar(a, b);
    }
}
