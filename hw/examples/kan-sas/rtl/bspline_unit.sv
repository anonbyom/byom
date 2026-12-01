module bspline_unit #(
    parameter int unsigned  G      = 5,
    parameter int unsigned  P      = 3,
    parameter bit           FIXED  = 1'b0,
    localparam int unsigned M      = G + P,
    localparam int unsigned N      = FIXED ? M : P + 1,
    localparam int unsigned IDX_W  = $clog2(M),
    localparam int unsigned PAIR_W = IDX_W + 8,
    localparam int unsigned ACTIVE = P + 1
) (
    input  logic                clk,
    input  logic [7:0]          x,
    input  logic                dense,
    output logic [N*PAIR_W-1:0] pairs
);
    logic [ACTIVE*PAIR_W-1:0] entry;
    logic [ACTIVE*PAIR_W-1:0] entry_q;
    logic [7:0]               x_q;
    logic                     dense_q;

    if (G == 5 && P == 3) begin : gen_g5p3
        bspline_rom_g5p3 u_rom (.x, .entry);
    end else if (G == 3 && P == 3) begin : gen_g3p3
        bspline_rom_g3p3 u_rom (.x, .entry);
    end else begin : gen_unsupported
        $fatal(1, "bspline_unit: no ROM for G %0d, P %0d (gen_bspline_rom.py)", G, P);
    end

    always_ff @(posedge clk) begin
        entry_q <= entry;
        x_q     <= x;
        dense_q <= dense;
    end

    for (genvar j = 0; j < N; j++) begin : gen_pair
        logic [PAIR_W-1:0] pair;
        if (FIXED) begin : gen_fixed
            logic [7:0] basis;
            always_comb begin
                basis = '0;
                for (int unsigned i = 0; i < ACTIVE; i++)
                    if (entry_q[PAIR_W*i + 8 +: IDX_W] == IDX_W'(j)) basis |= entry_q[PAIR_W*i +: 8];
            end
            assign pair = {IDX_W'(j), basis};
        end else begin : gen_active
            assign pair = entry_q[PAIR_W*j +: PAIR_W];
        end
        always_ff @(posedge clk) begin
            if (dense_q) pairs[PAIR_W*j +: PAIR_W] <= j == 0 ? {IDX_W'(0), x_q} : '0;
            else pairs[PAIR_W*j +: PAIR_W] <= pair;
        end
    end
endmodule : bspline_unit
