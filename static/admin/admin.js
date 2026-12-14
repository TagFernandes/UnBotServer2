/**
 * Lógica Alpine.js do Painel Administrativo UnBot-Server2 (/admin)
 */
function adminApp() {
  return {
    // Sessão e navegação
    verificandoSessao: true,
    autenticado: false,
    usuarioAdmin: "",
    abaAtiva: "dashboard",
    sidebarAberta: false,

    // Login
    loginForm: { username: "admin", password: "" },
    loginErro: "",
    loginCarregando: false,

    // Toast global
    toasts: [],
    _toastId: 0,

    // Módulo 1: Dashboard
    dashboard: null,
    dashboardCarregando: false,
    pixGatewaySalvando: false,
    _chartPedidos: null,

    // Módulo 1.5: Diagnóstico & Inicialização
    diagnostico: null,
    diagnosticoUltimoBoot: null,
    diagnosticoCarregando: false,
    diagnosticoOnlineCarregando: false,
    diagnosticoFiltro: "todos",
    diagnosticoBootExpandido: false,
    diagnosticoCooldown: 0,
    _diagnosticoCooldownTimer: null,

    // Módulo 2: Usuários
    usuarios: { itens: [], total: 0, page: 1, pages: 1, per_page: 25 },
    usuariosFiltro: { busca: "", premium: "todos" },
    usuariosCarregando: false,
    matriculaDireta: "",
    usuarioDetalhe: null,
    usuarioDetalheCarregando: false,
    usuarioSaldoForm: { bots: 0, indicacao: 0 },
    usuarioDadosForm: { cpf: "", nascimento: "", senha: "" },
    confirmarExclusaoUsuario: "",

    // Módulo 3: Pedidos
    pedidos: { itens: [], total: 0, page: 1, pages: 1, per_page: 25 },
    pedidosFiltro: { status: "", tipo: "", gateway: "", busca: "" },
    pedidosCarregando: false,
    pagbankResultado: null,

    // Módulo 4: Cupons
    cupons: [],
    cuponsCarregando: false,
    cupomModalAberto: false,
    cupomEditando: false,
    cupomForm: { codigo: "", desconto: 10, quantidade: 10 },

    // Módulo 5: Tasks
    tasks: { itens: [], total: 0, page: 1, pages: 1, per_page: 25 },
    tasksFiltro: { matricula: "", disciplina: "", complete: "", run: "" },
    tasksCarregando: false,
    taskParaExcluir: null,
    taskDevolverBot: false,

    // Módulo 6: Config & XPaths
    subAbaConfig: "config",
    configCampos: [],
    configValores: {},
    configCarregando: false,
    configSalvando: false,
    xpathsLista: [],
    xpathSelecionado: "xpaths",
    xpathConteudo: "",
    xpathCarregando: false,
    xpathSalvando: false,
    xpathSincronizando: false,
    xpathErroJson: "",

    // Módulo 7: Oferta (SIGAA)
    ofertaStatus: null,
    ofertaAtualizando: false,
    ofertaConfigForm: {
      OFERTA_MODO: "AUTO",
      OFERTA_ANO: 2026,
      OFERTA_SEMESTRE: 4,
      OFERTA_INTERVALO_HORAS: 12,
    },
    ofertaConfigSalvando: false,
    _ofertaPollTimer: null,
    _ofertaEstavaEmAndamento: false,
    ofertaBusca: "",
    ofertaResultados: [],
    ofertaBuscando: false,

    // Módulo 8: Manutenção & Logs
    subAbaManutencao: "logs",
    backups: [],
    backupCriando: false,
    resetForm: {
      tabelas: ["tasks", "pedidos", "saldos"],
      password: "",
      confirmacao: "",
    },
    resetExecutando: false,
    logs: { itens: [], arquivo: "", tamanho_kb: 0, existe: false },
    logsFiltro: { nivel: "ALL", busca: "", linhas: 150 },
    logsCarregando: false,
    logExpandido: null,

    async init() {
      await this.verificarSessao();
    },

    // ----------------- Helpers -----------------
    notificar(mensagem, tipo = "sucesso") {
      const id = ++this._toastId;
      this.toasts.push({ id, mensagem, tipo });
      setTimeout(() => {
        this.toasts = this.toasts.filter((t) => t.id !== id);
      }, 4500);
    },

    formatarMoeda(valor) {
      return Number(valor || 0).toLocaleString("pt-BR", {
        style: "currency",
        currency: "BRL",
      });
    },

    async api(url, options = {}) {
      const opts = {
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", ...(options.headers || {}) },
        ...options,
      };
      if (opts.body && typeof opts.body !== "string") {
        opts.body = JSON.stringify(opts.body);
      }
      const resp = await fetch(url, opts);
      let data = {};
      try {
        data = await resp.json();
      } catch (_) {}

      if (
        resp.status === 401 &&
        url !== "/admin/api/login" &&
        url !== "/admin/api/me" &&
        url !== "/admin/api/manutencao/reset"
      ) {
        this.autenticado = false;
        this.notificar("Sessão expirada. Faça login novamente.", "erro");
      }
      if (!resp.ok) {
        throw new Error(data.error || `Erro HTTP ${resp.status}`);
      }
      return data;
    },

    // ----------------- Auth -----------------
    async verificarSessao() {
      this.verificandoSessao = true;
      try {
        const res = await this.api("/admin/api/me");
        this.autenticado = true;
        this.usuarioAdmin = res.username || "admin";
        await this.carregarAba("dashboard");
      } catch (_) {
        this.autenticado = false;
      } finally {
        this.verificandoSessao = false;
      }
    },

    async fazerLogin() {
      this.loginErro = "";
      this.loginCarregando = true;
      try {
        const res = await this.api("/admin/api/login", {
          method: "POST",
          body: this.loginForm,
        });
        this.autenticado = true;
        this.usuarioAdmin = res.username || "admin";
        this.loginForm.password = "";
        this.notificar("Login realizado com sucesso.");
        await this.carregarAba("dashboard");
      } catch (err) {
        this.loginErro = err.message;
      } finally {
        this.loginCarregando = false;
      }
    },

    async fazerLogout() {
      this.pararPollingOferta();
      this.pararCooldownDiagnostico();
      try {
        await this.api("/admin/api/logout", { method: "POST" });
      } catch (_) {}
      this.autenticado = false;
      this.dashboard = null;
      this.diagnostico = null;
      this.diagnosticoUltimoBoot = null;
      this.notificar("Sessão encerrada.");
    },

    async carregarAba(aba) {
      if (aba !== "oferta") {
        this.pararPollingOferta();
      }
      this.abaAtiva = aba;
      this.sidebarAberta = false;
      if (aba === "dashboard") await this.carregarDashboard(false);
      else if (aba === "diagnostico") await this.carregarDiagnosticoLocal();
      else if (aba === "usuarios") await this.carregarUsuarios(1);
      else if (aba === "pedidos") await this.carregarPedidos(1);
      else if (aba === "cupons") await this.carregarCupons();
      else if (aba === "tasks") await this.carregarTasks(1);
      else if (aba === "config") {
        await this.carregarConfig();
        await this.carregarXPathsLista();
      } else if (aba === "oferta") {
        await this.carregarOfertaStatus(true);
      } else if (aba === "manutencao") {
        await Promise.all([this.carregarLogs(), this.carregarBackups()]);
      }
    },

    // ----------------- 1. Dashboard -----------------
    async carregarDashboard(checkFirestore = false) {
      this.dashboardCarregando = true;
      try {
        const q = checkFirestore ? "?check_firestore=1" : "";
        this.dashboard = await this.api(`/admin/api/dashboard${q}`);
        this.$nextTick(() => this.renderizarGraficoPedidos());
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.dashboardCarregando = false;
      }
    },

    async alternarGatewayPix(novoGateway) {
      const gw = String(novoGateway || "").toUpperCase();
      if (!["STRIPE", "PAGBANK"].includes(gw)) return;
      if (!confirm(`Alterar o gateway PIX ativo para ${gw}? Novos PIX passarão a ser gerados imediatamente na ${gw === "STRIPE" ? "Stripe" : "PagBank"}.`)) {
        return;
      }
      this.pixGatewaySalvando = true;
      try {
        const res = await this.api("/admin/api/config", {
          method: "PUT",
          body: { valores: { PIX_GATEWAY: gw } },
        });
        this.notificar(
          res.aviso
            ? `Gateway PIX alterado para ${gw}. Aviso: ${res.aviso}`
            : `Gateway PIX alterado para ${gw} com sucesso.`
        );
        await this.carregarDashboard(false);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.pixGatewaySalvando = false;
      }
    },

    renderizarGraficoPedidos() {
      const canvas = document.getElementById("chartPedidos");
      if (!canvas || !this.dashboard || typeof Chart === "undefined") return;
      if (this._chartPedidos) {
        this._chartPedidos.destroy();
      }
      const fin = this.dashboard.financeiro;
      this._chartPedidos = new Chart(canvas, {
        type: "doughnut",
        data: {
          labels: ["PIX Pagos", "PIX Pendentes", "PIX Cancelados", "Cartão Pagos"],
          datasets: [
            {
              data: [fin.pix_pagos, fin.pix_pendentes, fin.pix_cancelados, fin.card_pagos],
              backgroundColor: ["#10b981", "#f59e0b", "#64748b", "#6366f1"],
              borderWidth: 0,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: {
              position: "bottom",
              labels: { color: "#cbd5e1", boxWidth: 12, padding: 14 },
            },
          },
          cutout: "65%",
        },
      });
    },

    // ----------------- 2. Usuários -----------------
    async carregarUsuarios(page = 1) {
      this.usuariosCarregando = true;
      try {
        const params = new URLSearchParams({
          page: String(page),
          per_page: String(this.usuarios.per_page),
          busca: this.usuariosFiltro.busca.trim(),
          premium: this.usuariosFiltro.premium,
        });
        this.usuarios = await this.api(`/admin/api/usuarios?${params}`);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.usuariosCarregando = false;
      }
    },

    async abrirUsuario(matricula) {
      const mat = String(matricula || "").trim();
      if (!mat) return;
      this.usuarioDetalheCarregando = true;
      this.usuarioDetalhe = { matricula: mat, carregando: true };
      this.confirmarExclusaoUsuario = "";
      try {
        const dados = await this.api(`/admin/api/usuarios/${encodeURIComponent(mat)}`);
        this.usuarioDetalhe = dados;
        this.usuarioSaldoForm = {
          bots: dados.saldo.bot,
          indicacao: dados.saldo.indicacao,
        };
        this.usuarioDadosForm = {
          cpf: dados.cadastro.cpf || "",
          nascimento: dados.cadastro.nascimento || "",
          senha: "",
        };
      } catch (err) {
        this.usuarioDetalhe = null;
        this.notificar(err.message, "erro");
      } finally {
        this.usuarioDetalheCarregando = false;
      }
    },

    async ajustarSaldoUsuario(payload) {
      if (!this.usuarioDetalhe) return;
      const mat = this.usuarioDetalhe.matricula;
      try {
        const res = await this.api(`/admin/api/usuarios/${encodeURIComponent(mat)}/saldo`, {
          method: "PATCH",
          body: payload,
        });
        this.usuarioDetalhe.saldo.bot = res.bot;
        this.usuarioDetalhe.saldo.indicacao = res.indicacao;
        this.usuarioDetalhe.saldo.premium = res.premium;
        this.usuarioSaldoForm.bots = res.bot;
        this.usuarioSaldoForm.indicacao = res.indicacao;
        this.notificar(
          `Saldo de ${mat} atualizado (plano: ${res.premium ? "Premium" : "Free"}, bots: ${res.bot}, indicações: ${res.indicacao}).`
        );
        await this.carregarUsuarios(this.usuarios.page);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async salvarDadosUsuario() {
      if (!this.usuarioDetalhe) return;
      const mat = this.usuarioDetalhe.matricula;
      const body = {
        cpf: this.usuarioDadosForm.cpf,
        nascimento: this.usuarioDadosForm.nascimento,
      };
      if (this.usuarioDadosForm.senha.trim()) {
        body.senha = this.usuarioDadosForm.senha;
      }
      try {
        await this.api(`/admin/api/usuarios/${encodeURIComponent(mat)}/dados`, {
          method: "PATCH",
          body,
        });
        this.usuarioDadosForm.senha = "";
        this.notificar(`Dados cadastrais de ${mat} salvos no Firestore.`);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async excluirUsuario() {
      if (!this.usuarioDetalhe) return;
      const mat = this.usuarioDetalhe.matricula;
      if (this.confirmarExclusaoUsuario.trim() !== mat) {
        this.notificar(`Digite exatamente "${mat}" para confirmar a exclusão.`, "erro");
        return;
      }
      try {
        await this.api(`/admin/api/usuarios/${encodeURIComponent(mat)}`, { method: "DELETE" });
        this.usuarioDetalhe = null;
        this.notificar(`Conta ${mat} excluída permanentemente.`);
        await this.carregarUsuarios(this.usuarios.page);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    // ----------------- 3. Pedidos -----------------
    async carregarPedidos(page = 1) {
      this.pedidosCarregando = true;
      try {
        const params = new URLSearchParams({
          page: String(page),
          per_page: String(this.pedidos.per_page),
          status: this.pedidosFiltro.status,
          tipo: this.pedidosFiltro.tipo,
          gateway: this.pedidosFiltro.gateway,
          busca: this.pedidosFiltro.busca.trim(),
        });
        this.pedidos = await this.api(`/admin/api/pedidos?${params}`);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.pedidosCarregando = false;
      }
    },

    async consultarGateway(pixId) {
      try {
        const res = await this.api(`/admin/api/pedidos/${encodeURIComponent(pixId)}/consultar-gateway`, {
          method: "POST",
        });
        this.pagbankResultado = res;
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async consultarPagbank(pixId) {
      return this.consultarGateway(pixId);
    },

    async aprovarPix(pedido) {
      if (!confirm(`Confirmar aprovação manual do PIX ${pedido.pixID} e ativar acesso Premium para ${pedido.user}?`)) {
        return;
      }
      try {
        const res = await this.api(`/admin/api/pedidos/${encodeURIComponent(pedido.pixID)}/aprovar`, {
          method: "POST",
          body: {},
        });
        this.notificar(`PIX aprovado! Acesso Premium ativado para ${res.usuario}.`);
        await this.carregarPedidos(this.pedidos.page);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async cancelarPix(pedido) {
      if (!confirm(`Marcar o PIX ${pedido.pixID} do usuário ${pedido.user} como CANCELADO?`)) {
        return;
      }
      try {
        await this.api(`/admin/api/pedidos/${encodeURIComponent(pedido.pixID)}/cancelar`, {
          method: "POST",
        });
        this.notificar(`PIX ${pedido.pixID} marcado como cancelado.`);
        await this.carregarPedidos(this.pedidos.page);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    // ----------------- 4. Cupons -----------------
    async carregarCupons() {
      this.cuponsCarregando = true;
      try {
        const res = await this.api("/admin/api/cupons");
        this.cupons = res.itens || [];
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.cuponsCarregando = false;
      }
    },

    abrirNovoCupom() {
      this.cupomEditando = false;
      this.cupomForm = { codigo: "", desconto: 10, quantidade: 10 };
      this.cupomModalAberto = true;
    },

    abrirEditarCupom(c) {
      this.cupomEditando = true;
      this.cupomForm = { codigo: c.codigo, desconto: c.desconto, quantidade: c.quantidade };
      this.cupomModalAberto = true;
    },

    async salvarCupom() {
      try {
        if (this.cupomEditando) {
          await this.api(`/admin/api/cupons/${encodeURIComponent(this.cupomForm.codigo)}`, {
            method: "PUT",
            body: {
              desconto: Number(this.cupomForm.desconto),
              quantidade: Number(this.cupomForm.quantidade),
            },
          });
          this.notificar(`Cupom ${this.cupomForm.codigo} atualizado.`);
        } else {
          await this.api("/admin/api/cupons", {
            method: "POST",
            body: {
              codigo: this.cupomForm.codigo.trim().toUpperCase(),
              desconto: Number(this.cupomForm.desconto),
              quantidade: Number(this.cupomForm.quantidade),
            },
          });
          this.notificar(`Cupom ${this.cupomForm.codigo.toUpperCase()} criado.`);
        }
        this.cupomModalAberto = false;
        await this.carregarCupons();
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async deletarCupom(codigo) {
      if (!confirm(`Remover permanentemente o cupom "${codigo}"?`)) return;
      try {
        await this.api(`/admin/api/cupons/${encodeURIComponent(codigo)}`, { method: "DELETE" });
        this.notificar(`Cupom ${codigo} removido.`);
        await this.carregarCupons();
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    // ----------------- 5. Tasks -----------------
    async carregarTasks(page = 1) {
      this.tasksCarregando = true;
      try {
        const params = new URLSearchParams({
          page: String(page),
          per_page: String(this.tasks.per_page),
          matricula: this.tasksFiltro.matricula.trim(),
          disciplina: this.tasksFiltro.disciplina.trim(),
          complete: this.tasksFiltro.complete,
          run: this.tasksFiltro.run,
        });
        this.tasks = await this.api(`/admin/api/tasks?${params}`);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.tasksCarregando = false;
      }
    },

    async alternarCampoTask(task, campo) {
      const novoValor = campo === "run" ? !task.run : task.complete ? 0 : 1;
      try {
        await this.api(`/admin/api/tasks/${encodeURIComponent(task.id)}`, {
          method: "PATCH",
          body: { [campo]: novoValor },
        });
        task[campo] = novoValor;
        this.notificar(`Task ${task.codDisciplina} atualizada.`);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    abrirExcluirTask(task) {
      this.taskParaExcluir = task;
      this.taskDevolverBot = true;
    },

    async confirmarExcluirTask() {
      if (!this.taskParaExcluir) return;
      const t = this.taskParaExcluir;
      try {
        await this.api(
          `/admin/api/tasks/${encodeURIComponent(t.id)}?devolver_bot=${this.taskDevolverBot ? "true" : "false"}`,
          { method: "DELETE" }
        );
        this.taskParaExcluir = null;
        this.notificar(
          `Task ${t.codDisciplina} removida${this.taskDevolverBot ? " (+1 bot devolvido)" : ""}.`
        );
        await this.carregarTasks(this.tasks.page);
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    // ----------------- 6. Config & XPaths -----------------
    async carregarConfig() {
      this.configCarregando = true;
      try {
        const res = await this.api("/admin/api/config");
        this.configCampos = res.campos || [];
        const map = {};
        for (const c of this.configCampos) map[c.chave] = c.valor;
        this.configValores = map;
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.configCarregando = false;
      }
    },

    async salvarConfig() {
      this.configSalvando = true;
      try {
        const res = await this.api("/admin/api/config", {
          method: "PUT",
          body: { valores: this.configValores },
        });
        const qtd = Object.keys(res.alteracoes || {}).length;
        const msgBase = qtd > 0 ? `config.txt salvo (${qtd} campo(s) alterado(s)).` : "Nenhuma alteração detectada.";
        this.notificar(res.aviso ? `${msgBase} Aviso: ${res.aviso}` : msgBase);
        await this.carregarConfig();
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.configSalvando = false;
      }
    },

    xpathAtualMeta() {
      return (this.xpathsLista || []).find((item) => item.nome === this.xpathSelecionado) || null;
    },

    async carregarXPathsLista(recarregarSelecionado = true) {
      try {
        const res = await this.api("/admin/api/xpaths");
        this.xpathsLista = res.arquivos || [];
        if (recarregarSelecionado && this.xpathSelecionado) {
          await this.selecionarXPath(this.xpathSelecionado);
        }
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async selecionarXPath(nome) {
      this.xpathSelecionado = nome;
      this.xpathErroJson = "";
      this.xpathCarregando = true;
      try {
        const res = await this.api(`/admin/api/xpaths/${encodeURIComponent(nome)}`);
        this.xpathConteudo = res.conteudo || "{}";
        // Atualiza lista de metadados caso o GET tenha populado o cache do SQLite
        const listaRes = await this.api("/admin/api/xpaths");
        this.xpathsLista = listaRes.arquivos || this.xpathsLista;
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.xpathCarregando = false;
      }
    },

    validarEFormatarXPath() {
      this.xpathErroJson = "";
      try {
        const obj = JSON.parse(this.xpathConteudo);
        this.xpathConteudo = JSON.stringify(obj, null, 4);
        this.notificar("JSON válido e formatado.");
        return true;
      } catch (err) {
        this.xpathErroJson = err.message;
        this.notificar(`JSON inválido: ${err.message}`, "erro");
        return false;
      }
    },

    async salvarXPath() {
      if (!this.validarEFormatarXPath()) return;
      this.xpathSalvando = true;
      try {
        const res = await this.api(`/admin/api/xpaths/${encodeURIComponent(this.xpathSelecionado)}`, {
          method: "PUT",
          body: { conteudo: this.xpathConteudo },
        });
        this.xpathConteudo = res.conteudo;
        this.notificar(`${this.xpathSelecionado} salvo no Firebase e atualizado no SQLite.`);
        await this.carregarXPathsLista(false);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.xpathSalvando = false;
      }
    },

    async sincronizarXPaths() {
      this.xpathSincronizando = true;
      try {
        const res = await this.api("/admin/api/xpaths/sincronizar", {
          method: "POST",
          body: {},
        });
        this.xpathsLista = res.arquivos || this.xpathsLista;
        if (this.xpathSelecionado) {
          await this.selecionarXPath(this.xpathSelecionado);
        }
        this.notificar("XPaths sincronizados do Firebase com sucesso.");
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.xpathSincronizando = false;
      }
    },

    // ----------------- 7. Oferta (SIGAA) -----------------
    iniciarPollingOferta() {
      if (this._ofertaPollTimer) return;
      this._ofertaPollTimer = setInterval(() => {
        if (this.abaAtiva === "oferta" && this.autenticado) {
          this.carregarOfertaStatus(false);
        } else {
          this.pararPollingOferta();
        }
      }, 2000);
    },

    pararPollingOferta() {
      if (this._ofertaPollTimer) {
        clearInterval(this._ofertaPollTimer);
        this._ofertaPollTimer = null;
      }
    },

    async carregarOfertaStatus(sincronizarForm = false) {
      try {
        const status = await this.api("/admin/api/oferta/status");
        const emAndamento = Boolean(status?.coleta?.em_andamento);

        if (this._ofertaEstavaEmAndamento && !emAndamento) {
          if (status?.coleta?.ultimo_erro) {
            this.notificar(`Coleta encerrada com erro: ${status.coleta.ultimo_erro}`, "erro");
          } else {
            this.notificar(
              `Oferta atualizada! ${status.total_disciplinas || 0} disciplinas carregadas.`
            );
          }
        }
        this._ofertaEstavaEmAndamento = emAndamento;
        this.ofertaStatus = status;

        if (sincronizarForm) {
          this.ofertaConfigForm = {
            OFERTA_MODO: status.modo || "AUTO",
            OFERTA_ANO: status.ano_config || status.ano_efetivo || 2026,
            OFERTA_SEMESTRE: status.semestre_config || status.semestre_efetivo || 4,
            OFERTA_INTERVALO_HORAS: status.intervalo_horas || 12,
          };
        }

        if (emAndamento) {
          this.iniciarPollingOferta();
        } else {
          this.pararPollingOferta();
        }
      } catch (err) {
        this.pararPollingOferta();
        this.notificar(err.message, "erro");
      }
    },

    async salvarOfertaConfig() {
      this.ofertaConfigSalvando = true;
      try {
        await this.api("/admin/api/config", {
          method: "PUT",
          body: {
            valores: {
              OFERTA_MODO: this.ofertaConfigForm.OFERTA_MODO,
              OFERTA_ANO: this.ofertaConfigForm.OFERTA_ANO,
              OFERTA_SEMESTRE: this.ofertaConfigForm.OFERTA_SEMESTRE,
              OFERTA_INTERVALO_HORAS: this.ofertaConfigForm.OFERTA_INTERVALO_HORAS,
            },
          },
        });
        this.notificar("Configurações da oferta salvas no config.txt.");
        await this.carregarOfertaStatus(true);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.ofertaConfigSalvando = false;
      }
    },

    async forcarAtualizacaoOferta() {
      this.ofertaAtualizando = true;
      try {
        const res = await this.api("/admin/api/oferta/atualizar", { method: "POST" });
        this.ofertaStatus = res.status;
        this._ofertaEstavaEmAndamento = true;
        this.notificar(res.resultado?.mensagem || "Coleta de oferta iniciada em segundo plano.");
        this.iniciarPollingOferta();
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.ofertaAtualizando = false;
      }
    },

    baixarOfertaJson() {
      if (!this.ofertaStatus?.existe) return;
      window.location.href = "/admin/api/oferta/download";
    },

    async buscarOferta() {
      this.ofertaBuscando = true;
      try {
        const q = encodeURIComponent(this.ofertaBusca.trim());
        const res = await this.api(`/admin/api/oferta/buscar?q=${q}&limite=40`);
        this.ofertaResultados = res.itens || [];
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.ofertaBuscando = false;
      }
    },

    // ----------------- 8. Manutenção & Logs -----------------
    async carregarBackups() {
      try {
        const res = await this.api("/admin/api/manutencao/backups");
        this.backups = res.itens || [];
      } catch (err) {
        this.notificar(err.message, "erro");
      }
    },

    async criarBackupManual() {
      this.backupCriando = true;
      try {
        const res = await this.api("/admin/api/manutencao/backup", { method: "POST" });
        this.notificar(`Backup criado: ${res.backup.arquivo} (${res.backup.tamanho_kb} KB).`);
        await this.carregarBackups();
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.backupCriando = false;
      }
    },

    async executarResetSemestral() {
      if (this.resetForm.tabelas.length === 0) {
        this.notificar("Selecione ao menos uma tabela.", "erro");
        return;
      }
      if (this.resetForm.confirmacao.trim().toUpperCase() !== "RESETAR") {
        this.notificar("Digite exatamente RESETAR para confirmar.", "erro");
        return;
      }
      this.resetExecutando = true;
      try {
        const res = await this.api("/admin/api/manutencao/reset", {
          method: "POST",
          body: this.resetForm,
        });
        const resumo = Object.entries(res.removidos || {})
          .map(([t, n]) => `${t}: ${n}`)
          .join(", ");
        this.notificar(`Reset concluído (backup: ${res.backup.arquivo}). Removidos: ${resumo}`);
        this.resetForm.password = "";
        this.resetForm.confirmacao = "";
        await this.carregarBackups();
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.resetExecutando = false;
      }
    },

    async carregarLogs() {
      this.logsCarregando = true;
      this.logExpandido = null;
      try {
        const params = new URLSearchParams({
          nivel: this.logsFiltro.nivel,
          busca: this.logsFiltro.busca.trim(),
          linhas: String(this.logsFiltro.linhas),
        });
        this.logs = await this.api(`/admin/api/logs?${params}`);
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.logsCarregando = false;
      }
    },

    // ----------------- 9. Diagnóstico & Inicialização -----------------
    pararCooldownDiagnostico() {
      if (this._diagnosticoCooldownTimer) {
        clearInterval(this._diagnosticoCooldownTimer);
        this._diagnosticoCooldownTimer = null;
      }
      this.diagnosticoCooldown = 0;
    },

    iniciarCooldownDiagnostico(segundos) {
      this.pararCooldownDiagnostico();
      const total = Math.max(0, Number(segundos || 0));
      if (total <= 0) return;
      this.diagnosticoCooldown = total;
      this._diagnosticoCooldownTimer = setInterval(() => {
        if (this.diagnosticoCooldown <= 1) {
          this.pararCooldownDiagnostico();
        } else {
          this.diagnosticoCooldown -= 1;
        }
      }, 1000);
    },

    async carregarDiagnosticoLocal() {
      this.diagnosticoCarregando = true;
      try {
        const res = await this.api("/admin/api/diagnostico");
        this.diagnostico = res.diagnostico || null;
        this.diagnosticoUltimoBoot = res.ultimo_boot || null;
        if (res.cooldown_restante_segundos > 0) {
          this.iniciarCooldownDiagnostico(res.cooldown_restante_segundos);
        }
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.diagnosticoCarregando = false;
      }
    },

    async executarDiagnosticoOnline() {
      this.diagnosticoOnlineCarregando = true;
      try {
        const res = await this.api("/admin/api/diagnostico/online", {
          method: "POST",
        });
        this.diagnostico = res.diagnostico || null;
        this.diagnosticoUltimoBoot = res.ultimo_boot || null;
        if (res.cooldown_restante_segundos > 0) {
          this.iniciarCooldownDiagnostico(res.cooldown_restante_segundos);
        }
        const c = this.diagnostico?.contagem || {};
        if ((c.erro || 0) > 0) {
          this.notificar(`Checagem concluída com ${c.erro} erro(s) e ${c.aviso || 0} aviso(s).`, "erro");
        } else if ((c.aviso || 0) > 0) {
          this.notificar(`Checagem concluída: ${c.ok || 0} OK e ${c.aviso} aviso(s).`);
        } else {
          this.notificar(`Checagem completa aprovada: todos os ${c.ok || 0} itens OK.`);
        }
      } catch (err) {
        this.notificar(err.message, "erro");
      } finally {
        this.diagnosticoOnlineCarregando = false;
      }
    },

    diagnosticoCategorias() {
      const itens = this.diagnostico?.itens || [];
      const filtrados = itens.filter((it) => {
        if (this.diagnosticoFiltro === "problemas") {
          return it.status === "erro" || it.status === "aviso";
        }
        if (this.diagnosticoFiltro === "externas") {
          return it.categoria === "Integrações Externas";
        }
        return true;
      });
      const mapa = new Map();
      for (const it of filtrados) {
        if (!mapa.has(it.categoria)) {
          mapa.set(it.categoria, []);
        }
        mapa.get(it.categoria).push(it);
      }
      return Array.from(mapa.entries()).map(([nome, lista]) => ({
        nome,
        itens: lista,
      }));
    },

    classeBadgeDiagnostico(status) {
      if (status === "ok") return "bg-emerald-950 text-emerald-300 border border-emerald-700/50";
      if (status === "aviso") return "bg-amber-950 text-amber-300 border border-amber-700/50";
      if (status === "erro") return "bg-rose-950 text-rose-300 border border-rose-700/50";
      return "bg-slate-800 text-slate-300 border border-slate-700/60";
    },

    rotuloStatusDiagnostico(status) {
      if (status === "ok") return "OK";
      if (status === "aviso") return "AVISO";
      if (status === "erro") return "ERRO";
      return "SOB DEMANDA";
    },
  };
}
