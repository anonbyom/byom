module nm_pe #(
    parameter int unsigned  N       = 4,
    parameter int unsigned  M       = 8,
    parameter bit           FIXED   = 1'b0,
    parameter bit           CASCADE = 1'b1,
    parameter bit           SUM_IN  = 1'b1,
    localparam int unsigned IDX_W   = $clog2(M),
    localparam int unsigned PAIR_W  = IDX_W + 8
) (
    input  logic                clk,
    input  logic [N*PAIR_W-1:0] pairs,
    input  logic [8*M-1:0]      weights,
    input  logic [47:0]         sum_in,
    output logic [47:0]         sum,
    output logic [47:0]         sum_out
);
    logic [47:0] chain_p     [N];
    logic [47:0] chain_pcout [N];

    assign sum     = chain_p[N-1];
    assign sum_out = CASCADE ? chain_pcout[N-1] : chain_p[N-1];

    for (genvar j = 0; j < N; j++) begin : gen_lane
        localparam bit FIRST  = j == 0;
        localparam bit FROM_C = FIRST && SUM_IN && !CASCADE;
        localparam bit FROM_P = !FIRST || SUM_IN && CASCADE;

        logic [IDX_W-1:0] index;
        logic [7:0]       value;
        logic [7:0]       weight;
        logic [15:0]      operands;
        logic [47:0]      chain_in;

        if (FIRST) begin : gen_first
            assign chain_in = FROM_P ? sum_in : 48'd0;
        end else begin : gen_next
            assign chain_in = chain_pcout[j-1];
        end

        assign index  = pairs[PAIR_W*j + 8 +: IDX_W];
        assign value  = pairs[PAIR_W*j +: 8];
        assign weight = FIXED ? weights[8*j +: 8] : weights[8*index +: 8];

        if (FIRST) begin : gen_now
            assign operands = {weight, value};
        end else begin : gen_wait
            logic [15:0] wait_q [j];
            always_ff @(posedge clk) begin
                wait_q[0] <= {weight, value};
                for (int i = 1; i < j; i++) wait_q[i] <= wait_q[i-1];
            end
            assign operands = wait_q[j-1];
        end

        DSP48E2 #(
            .ACASCREG      (1),
            .ADREG         (0),
            .ALUMODEREG    (0),
            .AMULTSEL      ("A"),
            .AREG          (1),
            .BCASCREG      (1),
            .BMULTSEL      ("B"),
            .BREG          (1),
            .B_INPUT       ("DIRECT"),
            .CARRYINREG    (0),
            .CARRYINSELREG (0),
            .CREG          (FROM_C ? 1 : 0),
            .DREG          (0),
            .INMODEREG     (0),
            .MREG          (1),
            .OPMODEREG     (0),
            .PREADDINSEL   ("A"),
            .PREG          (1),
            .USE_MULT      ("MULTIPLY"),
            .USE_SIMD      ("ONE48")
        ) dsp (
            .A             ({{22{operands[7]}}, operands[7:0]}),
            .ACIN          ('0),
            .ALUMODE       ('0),
            .B             ({{10{operands[15]}}, operands[15:8]}),
            .BCIN          ('0),
            .BCOUT         (),
            .C             (FROM_C ? sum_in : 48'd0),
            .CARRYCASCIN   (1'b0),
            .CARRYIN       (1'b0),
            .CARRYINSEL    ('0),
            .CEA1          (1'b1),
            .CEA2          (1'b1),
            .CEAD          (1'b0),
            .CEALUMODE     (1'b1),
            .CEB1          (1'b1),
            .CEB2          (1'b1),
            .CEC           (FROM_C ? 1'b1 : 1'b0),
            .CECARRYIN     (1'b1),
            .CECTRL        (1'b1),
            .CED           (1'b0),
            .CEINMODE      (1'b1),
            .CEM           (1'b1),
            .CEP           (1'b1),
            .CLK           (clk),
            .D             ('0),
            .INMODE        (5'b00000),
            .MULTSIGNIN    (1'b0),
            .OPMODE        (FROM_P ? 9'b000010101 : 9'b000110101),
            .P             (chain_p[j]),
            .PCIN          (chain_in),
            .PCOUT         (chain_pcout[j]),
            .RSTA          (1'b0),
            .RSTALLCARRYIN (1'b0),
            .RSTALUMODE    (1'b0),
            .RSTB          (1'b0),
            .RSTC          (1'b0),
            .RSTCTRL       (1'b0),
            .RSTD          (1'b0),
            .RSTINMODE     (1'b0),
            .RSTM          (1'b0),
            .RSTP          (1'b0)
        );
    end
endmodule : nm_pe
