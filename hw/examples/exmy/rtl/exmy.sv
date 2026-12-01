package mul_shape;
    localparam int unsigned LATENCY = 2;
endpackage : mul_shape

package add_shape;
    localparam int unsigned   STAGES  = exmy_format::ADD_STAGES;
    localparam bit            FLOAT   = 1'b1;
    localparam bit            ACC_OWN = exmy_format::ACC_OWN;
    localparam int unsigned   VW      = 10 + exmy_format::M;
    localparam logic [VW-1:0] ZERO    = {1'b1, (VW - 1)'(0)};
endpackage : add_shape

module mul_impl
    import exmy_format::*, add_shape::VW, add_shape::ZERO;
(
    input  logic                 clk,
    input  logic        [15:0]   w     [1],
    input  logic        [15:0]   a     [2],
    output logic signed [VW-1:0] ones  [1][2],
    output logic                 carry [1][2]
);
    localparam string       ARITH_FORMAT     = "exmy";
    localparam int unsigned ARITH_M          = M;
    localparam int unsigned ARITH_E          = E;
    localparam int unsigned ARITH_KW         = 8;
    localparam int unsigned ARITH_B_PROD     = B_PROD;
    localparam int unsigned ARITH_B_ACC      = B_ACC;
    localparam bit          ARITH_RNE        = 1'b0;
    localparam int unsigned ARITH_ADD_STAGES = ADD_STAGES;
    localparam int          EMIN             = -int'(B_PROD);
    localparam int          EMAX             = (1 << E) - 1 - int'(B_PROD);

    (* use_dsp = "yes" *) logic [33:0] both, both_q;
    assign both = {1'b1, a[1][6:0], 10'b0, 1'b1, a[0][6:0]} * {1'b1, w[0][6:0]};
    always_ff @(posedge clk) both_q <= both;

    for (genvar row = 0; row < 2; row++) begin : gen_row
        logic              zero, sign;
        logic signed [9:0] k, exponent;
        logic [15:0]       product;
        always_ff @(posedge clk) begin
            zero <= a[row][14:7] == '0 || w[0][14:7] == '0;
            sign <= a[row][15] ^ w[0][15];
            k    <= 10'(a[row][14:7]) + 10'(w[0][14:7]) - 10'd254;
        end
        assign product  = row ? both_q[33:18] : both_q[15:0];
        assign exponent = k + 10'(product[15]);
        always_ff @(posedge clk)
            if (zero || exponent < EMIN)
                ones[0][row] <= ZERO;
            else if (exponent > EMAX)
                ones[0][row] <= {1'b0, sign, 8'(EMAX), {M{1'b1}}};
            else
                ones[0][row] <= {1'b0, sign, 8'(exponent), product[15] ? product[14 -: M] : product[13 -: M]};
        assign carry[0][row] = 1'b0;
    end
endmodule : mul_impl

module add_impl
    import exmy_format::*, add_shape::VW, add_shape::ZERO;
#(
    parameter int unsigned P_BITS    = VW,
    parameter int unsigned PROD_BITS = VW
) (
    input  logic          clk,
    input  logic [VW-1:0] psum_in,
    input  logic [VW-1:0] ones,
    input  logic          carry,
    output logic [VW-1:0] psum
);
    localparam int unsigned W    = M + 4;
    localparam int          EMIN = -int'(B_ACC);
    localparam int          EMAX = (1 << E) - 1 - int'(B_ACC);

    logic              zx, zy, sx, sy, x_big, zb, zs;
    logic signed [7:0] kx, ky, k, ks;
    logic [M-1:0]      fx, fy, fb, fs;
    logic              sign;
    logic [3:0]        shift;
    logic [W-1:0]      minor, shifted, lesser;
    logic [W:0]        sum;
    assign {zx, sx, kx, fx} = ones;
    assign {zy, sy, ky, fy} = psum_in;
    assign x_big   = zy || !zx && {~kx[7], kx[6:0], fx} >= {~ky[7], ky[6:0], fy};
    assign {zb, sign, k, fb} = x_big ? {zx, sx, kx, fx} : {zy, sy, ky, fy};
    assign {zs, ks, fs}      = x_big ? {zy, ky, fy} : {zx, kx, fx};
    assign shift   = 9'(k) - 9'(ks) > 9'(W) ? 4'(W) : 4'(k - ks);
    assign minor   = {~zs, fs, 3'b000};
    assign shifted = minor >> shift;
    assign lesser  = {shifted[W-1:1], shifted[0] | (minor & ~({W{1'b1}} << shift)) != '0};
    assign sum     = sx ^ sy ? {1'b0, ~zb, fb, 3'b000} - lesser : {1'b0, ~zb, fb, 3'b000} + lesser;

    logic [W:0]        sum_q;
    logic              sign_q;
    logic signed [7:0] k_q;
    if (ADD_STAGES == 2) begin : gen_align_q
        always_ff @(posedge clk) {sum_q, sign_q, k_q} <= {sum, sign, k};
    end else begin : gen_align
        assign {sum_q, sign_q, k_q} = {sum, sign, k};
    end

    logic [3:0]        lz;
    logic [W-1:0]      normal;
    logic signed [9:0] exponent;
    always_comb begin
        lz = 4'(W);
        for (int i = 0; i < W; i++)
            if (sum_q[i]) lz = 4'(W - 1 - i);
        normal   = sum_q[W] ? sum_q[W:1] : sum_q[W-1:0] << lz;
        exponent = sum_q[W] ? 10'(k_q) + 10'sd1 : 10'(k_q) - 10'(lz);
    end
    always_ff @(posedge clk)
        if (sum_q == '0 || exponent < EMIN)
            psum <= ZERO;
        else if (exponent > EMAX)
            psum <= {1'b0, sign_q, 8'(EMAX), {M{1'b1}}};
        else
            psum <= {1'b0, sign_q, 8'(exponent), normal[W-2 -: M]};
endmodule : add_impl

module sum_impl
    import exmy_format::M, add_shape::VW;
#(
    parameter int unsigned P_BITS = VW
) (
    input  logic [VW-1:0] sum,
    output logic [15:0]   value
);
    logic              zero, sign;
    logic signed [7:0] k;
    logic [M-1:0]      f;
    assign {zero, sign, k, f} = sum;
    assign value = zero ? 16'h0000 : {sign, 8'(k + 127), 7'(f) << (7 - M)};
endmodule : sum_impl
